"""Authentication routes: TOTP login, CSRF cookies, Bearer device tokens, Passkeys, and step-up."""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, Response, status
from pydantic import BaseModel, Field
from webauthn import (
    generate_authentication_options,
    generate_registration_options,
    options_to_json,
    verify_authentication_response,
    verify_registration_response,
)
from webauthn.helpers import base64url_to_bytes, bytes_to_base64url
from webauthn.helpers.exceptions import WebAuthnException
from webauthn.helpers.structs import (
    AuthenticatorSelectionCriteria,
    PublicKeyCredentialDescriptor,
    ResidentKeyRequirement,
    UserVerificationRequirement,
)

from app.auth import (
    Principal,
    create_auth_session,
    extract_client_ip,
    is_locked_out,
    record_audit,
    record_login_attempt,
    require_principal,
    require_step_up,
    session_cookie_name,
    verify_password,
    verify_totp,
)
from app.config import Settings

router = APIRouter(prefix="/api/auth", tags=["auth"])

_WEBAUTHN_CHALLENGE_TTL_SECONDS = 300


class LoginRequest(BaseModel):
    username: str = Field(min_length=1, max_length=128)
    password: str = Field(min_length=1, max_length=1024)
    totp_code: str = Field(default="", max_length=16)
    client_type: Literal["web", "native"] = "web"
    device_name: str = Field(default="", max_length=128)
    remember_device: bool = False


class StepUpRequest(BaseModel):
    totp_code: str = Field(default="", max_length=16)


class PasskeyRegisterVerifyRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=128)
    credential: dict[str, Any]
    device_name: str = Field(default="Passkey", max_length=128)


class PasskeyLoginOptionsRequest(BaseModel):
    username: str = Field(default="", max_length=128)


class PasskeyLoginVerifyRequest(BaseModel):
    challenge_id: str = Field(min_length=1, max_length=128)
    credential: dict[str, Any]
    client_type: Literal["web", "native"] = "web"
    device_name: str = Field(default="Passkey", max_length=128)


def _issue_session_response(
    *,
    response: Response,
    settings: Settings,
    auth_mode: str,
    session_id: str,
    user_id: int,
    username: str,
    raw_token: str,
    csrf_token: str,
    expires_at: float,
) -> dict[str, Any]:
    if auth_mode == "cookie":
        max_age = max(60, int(expires_at - time.time()))
        response.set_cookie(
            key=session_cookie_name(settings),
            value=raw_token,
            max_age=max_age,
            path="/",
            httponly=True,
            secure=settings.secure_cookies,
            samesite="strict",
        )
        return {
            "authenticated": True,
            "auth_mode": "cookie",
            "session_id": session_id,
            "user_id": user_id,
            "username": username,
            "csrf_token": csrf_token,
            "expires_at": expires_at,
        }

    return {
        "authenticated": True,
        "auth_mode": "bearer",
        "session_id": session_id,
        "user_id": user_id,
        "username": username,
        "access_token": raw_token,
        "token_type": "Bearer",
        "expires_at": expires_at,
    }


@router.get("/config")
async def auth_config(request: Request) -> dict[str, bool]:
    """Public auth capabilities so LoginView only renders TOTP when enabled."""
    settings: Settings = request.app.state.settings
    return {"require_totp": bool(settings.require_totp)}


@router.post("/login")
async def login(body: LoginRequest, request: Request, response: Response) -> dict[str, Any]:
    """Authenticate with Argon2id password + mandatory RFC 6238 TOTP."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    username = body.username.strip()
    client_ip = extract_client_ip(request, settings)
    user_agent = request.headers.get("user-agent", "")

    async with db.connect() as conn:
        if await is_locked_out(
            conn, username=username, ip_address=client_ip, settings=settings, now=now
        ):
            await record_audit(
                conn,
                "auth.login_lockout",
                username=username,
                ip_address=client_ip,
                status_label="blocked",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Try again later.",
                headers={"Retry-After": str(settings.lockout_window_seconds)},
            )

        user_row = await (
            await conn.execute(
                "SELECT id, username, password_hash, totp_secret, is_active FROM users WHERE username = ?",
                (username,),
            )
        ).fetchone()

        stored_hash = str(user_row["password_hash"]) if user_row else None
        password_ok = verify_password(stored_hash, body.password)
        if settings.require_totp:
            totp_ok = (
                verify_totp(str(user_row["totp_secret"]), body.totp_code)
                if user_row
                else False
            )
        else:
            totp_ok = True
        active_ok = bool(user_row["is_active"]) if user_row else False

        if not (user_row and active_ok and password_ok and totp_ok):
            await record_login_attempt(
                conn,
                username=username,
                ip_address=client_ip,
                succeeded=False,
                reason="invalid_credentials",
                now=now,
            )
            await record_audit(
                conn,
                "auth.login_failed",
                user_id=int(user_row["id"]) if user_row else None,
                username=username,
                ip_address=client_ip,
                status_label="failed",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=(
                    "Invalid credentials or TOTP code"
                    if settings.require_totp
                    else "Invalid username or password"
                ),
            )

        auth_mode = "bearer" if body.client_type == "native" else "cookie"
        await record_login_attempt(
            conn,
            username=username,
            ip_address=client_ip,
            succeeded=True,
            reason=f"totp_{auth_mode}",
            now=now,
        )
        session_ttl = (
            settings.native_session_ttl_seconds
            if (auth_mode == "bearer" or body.remember_device)
            else settings.session_ttl_seconds
        )
        session_id, raw_token, csrf_token, expires_at = await create_auth_session(
            conn,
            user_id=int(user_row["id"]),
            auth_mode=auth_mode,
            device_name=body.device_name,
            ip_address=client_ip,
            user_agent=user_agent,
            settings=settings,
            now=now,
            ttl_seconds=session_ttl,
        )
        await record_audit(
            conn,
            "auth.login_success",
            user_id=int(user_row["id"]),
            username=str(user_row["username"]),
            target=session_id,
            ip_address=client_ip,
            detail={"auth_mode": auth_mode},
            now=now,
        )
        await conn.commit()

    return _issue_session_response(
        response=response,
        settings=settings,
        auth_mode=auth_mode,
        session_id=session_id,
        user_id=int(user_row["id"]),
        username=str(user_row["username"]),
        raw_token=raw_token,
        csrf_token=csrf_token,
        expires_at=expires_at,
    )


@router.post("/logout")
async def logout(
    request: Request,
    response: Response,
    principal: Principal = Depends(require_principal),
) -> dict[str, bool]:
    """Revoke the current session and clear cookie when using browser auth."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    client_ip = extract_client_ip(request, settings)

    async with db.connect() as conn:
        await conn.execute(
            "UPDATE auth_sessions SET revoked_at = ? WHERE id = ? AND revoked_at IS NULL",
            (now, principal.session_id),
        )
        await record_audit(
            conn,
            "auth.logout",
            user_id=principal.user_id,
            username=principal.username,
            target=principal.session_id,
            ip_address=client_ip,
            now=now,
        )
        await conn.commit()

    if principal.auth_mode == "cookie":
        response.delete_cookie(
            key=session_cookie_name(settings),
            path="/",
            httponly=True,
            secure=settings.secure_cookies,
            samesite="strict",
        )
    return {"ok": True}


@router.get("/me")
async def me(
    request: Request, principal: Principal = Depends(require_principal)
) -> dict[str, Any]:
    """Return authenticated user profile and step-up MFA freshness."""
    settings: Settings = request.app.state.settings
    now = time.time()
    return {
        "user_id": principal.user_id,
        "username": principal.username,
        "auth_mode": principal.auth_mode,
        "session_id": principal.session_id,
        "csrf_token": principal.csrf_token if principal.auth_mode == "cookie" else None,
        "last_mfa_at": principal.last_mfa_at,
        "step_up_valid": (not settings.require_totp)
        or ((now - principal.last_mfa_at) <= settings.step_up_ttl_seconds),
    }


@router.post("/step-up")
async def step_up(
    body: StepUpRequest,
    request: Request,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Refresh 15-minute step-up MFA timestamp using a valid 6-digit TOTP code."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    client_ip = extract_client_ip(request, settings)

    async with db.connect() as conn:
        if not settings.require_totp:
            await conn.execute(
                "UPDATE auth_sessions SET last_mfa_at = ? WHERE id = ?",
                (now, principal.session_id),
            )
            await conn.commit()
            return {
                "ok": True,
                "last_mfa_at": now,
                "expires_in": settings.step_up_ttl_seconds,
            }

        if await is_locked_out(
            conn,
            username=principal.username,
            ip_address=client_ip,
            settings=settings,
            now=now,
        ):
            await record_audit(
                conn,
                "auth.step_up_lockout",
                user_id=principal.user_id,
                username=principal.username,
                target=principal.session_id,
                ip_address=client_ip,
                status_label="blocked",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed MFA attempts. Try again later.",
                headers={"Retry-After": str(settings.lockout_window_seconds)},
            )

        user_row = await (
            await conn.execute(
                "SELECT totp_secret FROM users WHERE id = ? AND is_active = 1",
                (principal.user_id,),
            )
        ).fetchone()
        if user_row is None or not verify_totp(
            str(user_row["totp_secret"]), body.totp_code
        ):
            await record_login_attempt(
                conn,
                username=principal.username,
                ip_address=client_ip,
                succeeded=False,
                reason="step_up_invalid_totp",
                now=now,
            )
            await record_audit(
                conn,
                "auth.step_up_failed",
                user_id=principal.user_id,
                username=principal.username,
                target=principal.session_id,
                ip_address=client_ip,
                status_label="failed",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid TOTP code",
            )

        await record_login_attempt(
            conn,
            username=principal.username,
            ip_address=client_ip,
            succeeded=True,
            reason="step_up_totp",
            now=now,
        )
        await conn.execute(
            "UPDATE auth_sessions SET last_mfa_at = ? WHERE id = ?",
            (now, principal.session_id),
        )
        await record_audit(
            conn,
            "auth.step_up_success",
            user_id=principal.user_id,
            username=principal.username,
            target=principal.session_id,
            ip_address=client_ip,
            now=now,
        )
        await conn.commit()

    return {
        "ok": True,
        "last_mfa_at": now,
        "expires_in": settings.step_up_ttl_seconds,
    }


@router.get("/devices")
async def list_devices(
    request: Request, principal: Principal = Depends(require_principal)
) -> dict[str, list[dict[str, Any]]]:
    """List active non-revoked sessions and native devices for the signed-in user."""
    db = request.app.state.db
    now = time.time()
    async with db.connect() as conn:
        rows = await (
            await conn.execute(
                """
                SELECT id, auth_mode, device_name, ip_address, last_seen_at, expires_at, created_at
                FROM auth_sessions
                WHERE user_id = ? AND revoked_at IS NULL AND expires_at > ?
                ORDER BY last_seen_at DESC
                """,
                (principal.user_id, now),
            )
        ).fetchall()

    devices = [
        {
            "session_id": str(row["id"]),
            "auth_mode": str(row["auth_mode"]),
            "device_name": str(row["device_name"]),
            "ip_address": str(row["ip_address"]),
            "last_seen_at": float(row["last_seen_at"]),
            "expires_at": float(row["expires_at"]),
            "created_at": float(row["created_at"]),
            "is_current": str(row["id"]) == principal.session_id,
        }
        for row in rows
    ]
    return {"devices": devices}


@router.delete("/devices/{session_id}")
async def revoke_device(
    session_id: str,
    request: Request,
    response: Response,
    principal: Principal = Depends(require_principal),
) -> dict[str, Any]:
    """Revoke an active web or native device session."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    client_ip = extract_client_ip(request, settings)

    async with db.connect() as conn:
        cursor = await conn.execute(
            """
            UPDATE auth_sessions
            SET revoked_at = ?
            WHERE id = ? AND user_id = ? AND revoked_at IS NULL
            """,
            (now, session_id, principal.user_id),
        )
        if cursor.rowcount == 0:
            raise HTTPException(
                status_code=status.HTTP_404_NOT_FOUND,
                detail="Session not found",
            )
        await record_audit(
            conn,
            "auth.device_revoked",
            user_id=principal.user_id,
            username=principal.username,
            target=session_id,
            ip_address=client_ip,
            now=now,
        )
        await conn.commit()

    if session_id == principal.session_id and principal.auth_mode == "cookie":
        response.delete_cookie(
            key=session_cookie_name(settings),
            path="/",
            httponly=True,
            secure=settings.secure_cookies,
            samesite="strict",
        )
    return {"ok": True, "revoked_session_id": session_id}


@router.post("/passkeys/register/options")
async def passkey_register_options(
    request: Request,
    principal: Principal = Depends(require_step_up),
) -> dict[str, Any]:
    """Generate WebAuthn registration options for the authenticated user."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()

    async with db.connect() as conn:
        rows = await (
            await conn.execute(
                "SELECT credential_id FROM passkey_credentials WHERE user_id = ?",
                (principal.user_id,),
            )
        ).fetchall()
        exclude = [
            PublicKeyCredentialDescriptor(id=base64url_to_bytes(str(row["credential_id"])))
            for row in rows
        ]
        options = generate_registration_options(
            rp_id=settings.rp_id,
            rp_name=settings.rp_name,
            user_id=str(principal.user_id).encode("utf-8"),
            user_name=principal.username,
            user_display_name=principal.username,
            exclude_credentials=exclude,
            authenticator_selection=AuthenticatorSelectionCriteria(
                resident_key=ResidentKeyRequirement.PREFERRED,
                user_verification=UserVerificationRequirement.PREFERRED,
            ),
        )
        challenge_id = uuid.uuid4().hex
        challenge_b64 = bytes_to_base64url(options.challenge)
        await conn.execute(
            """
            INSERT INTO webauthn_challenges (id, user_id, ceremony, challenge, expires_at, used_at, created_at)
            VALUES (?, ?, 'register', ?, ?, NULL, ?)
            """,
            (
                challenge_id,
                principal.user_id,
                challenge_b64,
                now + _WEBAUTHN_CHALLENGE_TTL_SECONDS,
                now,
            ),
        )
        await conn.commit()

    return {
        "challenge_id": challenge_id,
        "options": json.loads(options_to_json(options)),
    }


@router.post("/passkeys/register/verify")
async def passkey_register_verify(
    body: PasskeyRegisterVerifyRequest,
    request: Request,
    principal: Principal = Depends(require_step_up),
) -> dict[str, Any]:
    """Verify WebAuthn passkey registration and store credential."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    client_ip = extract_client_ip(request, settings)

    async with db.connect() as conn:
        challenge_row = await (
            await conn.execute(
                """
                UPDATE webauthn_challenges
                SET used_at = ?
                WHERE id = ?
                  AND user_id = ?
                  AND ceremony = 'register'
                  AND used_at IS NULL
                  AND expires_at > ?
                RETURNING challenge
                """,
                (now, body.challenge_id, principal.user_id, now),
            )
        ).fetchone()
        if challenge_row is None:
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Invalid or expired WebAuthn challenge",
            )

        try:
            verified = verify_registration_response(
                credential=body.credential,
                expected_challenge=base64url_to_bytes(str(challenge_row["challenge"])),
                expected_origin=settings.expected_webauthn_origins(),
                expected_rp_id=settings.rp_id,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
            await record_audit(
                conn,
                "auth.passkey_register_failed",
                user_id=principal.user_id,
                username=principal.username,
                ip_address=client_ip,
                status_label="failed",
                detail={"error": str(exc)},
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_400_BAD_REQUEST,
                detail="Passkey registration verification failed",
            ) from exc

        cred_id_b64 = bytes_to_base64url(verified.credential_id)
        transports = body.credential.get("response", {}).get("transports", [])
        if not isinstance(transports, list):
            transports = []

        try:
            await conn.execute(
                """
                INSERT INTO passkey_credentials (
                    user_id, credential_id, public_key, sign_count, transports_json, device_name, created_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    principal.user_id,
                    cred_id_b64,
                    bytes(verified.credential_public_key),
                    int(verified.sign_count),
                    json.dumps(transports),
                    body.device_name.strip() or "Passkey",
                    now,
                ),
            )
        except sqlite3.IntegrityError as exc:
            await conn.rollback()
            raise HTTPException(
                status_code=status.HTTP_409_CONFLICT,
                detail="Passkey credential already registered",
            ) from exc
        await record_audit(
            conn,
            "auth.passkey_registered",
            user_id=principal.user_id,
            username=principal.username,
            target=cred_id_b64,
            ip_address=client_ip,
            now=now,
        )
        await conn.commit()

    return {"ok": True, "credential_id": cred_id_b64}


@router.post("/passkeys/login/options")
async def passkey_login_options(
    body: PasskeyLoginOptionsRequest, request: Request
) -> dict[str, Any]:
    """Generate WebAuthn authentication options for passkey sign-in."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    username = body.username.strip()
    client_ip = extract_client_ip(request, settings)

    async with db.connect() as conn:
        if await is_locked_out(
            conn, username=username, ip_address=client_ip, settings=settings, now=now
        ):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Try again later.",
                headers={"Retry-After": str(settings.lockout_window_seconds)},
            )

        allow_creds: list[PublicKeyCredentialDescriptor] | None = None
        target_user_id: int | None = None
        if username:
            user_row = await (
                await conn.execute(
                    "SELECT id FROM users WHERE username = ? AND is_active = 1",
                    (username,),
                )
            ).fetchone()
            if user_row is not None:
                target_user_id = int(user_row["id"])
                cred_rows = await (
                    await conn.execute(
                        "SELECT credential_id FROM passkey_credentials WHERE user_id = ?",
                        (target_user_id,),
                    )
                ).fetchall()
                if cred_rows:
                    allow_creds = [
                        PublicKeyCredentialDescriptor(
                            id=base64url_to_bytes(str(row["credential_id"]))
                        )
                        for row in cred_rows
                    ]

        options = generate_authentication_options(
            rp_id=settings.rp_id,
            allow_credentials=allow_creds,
            user_verification=UserVerificationRequirement.REQUIRED,
        )
        challenge_id = uuid.uuid4().hex
        challenge_b64 = bytes_to_base64url(options.challenge)
        await conn.execute(
            """
            INSERT INTO webauthn_challenges (id, user_id, ceremony, challenge, expires_at, used_at, created_at)
            VALUES (?, ?, 'login', ?, ?, NULL, ?)
            """,
            (
                challenge_id,
                target_user_id,
                challenge_b64,
                now + _WEBAUTHN_CHALLENGE_TTL_SECONDS,
                now,
            ),
        )
        await conn.commit()

    return {
        "challenge_id": challenge_id,
        "options": json.loads(options_to_json(options)),
    }


@router.post("/passkeys/login/verify")
async def passkey_login_verify(
    body: PasskeyLoginVerifyRequest, request: Request, response: Response
) -> dict[str, Any]:
    """Verify WebAuthn passkey assertion and issue cookie or bearer session."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()
    client_ip = extract_client_ip(request, settings)
    user_agent = request.headers.get("user-agent", "")

    async with db.connect() as conn:
        if await is_locked_out(
            conn, username="", ip_address=client_ip, settings=settings, now=now
        ):
            raise HTTPException(
                status_code=status.HTTP_429_TOO_MANY_REQUESTS,
                detail="Too many failed login attempts. Try again later.",
                headers={"Retry-After": str(settings.lockout_window_seconds)},
            )

        challenge_row = await (
            await conn.execute(
                """
                UPDATE webauthn_challenges
                SET used_at = ?
                WHERE id = ?
                  AND ceremony = 'login'
                  AND used_at IS NULL
                  AND expires_at > ?
                RETURNING user_id, challenge
                """,
                (now, body.challenge_id, now),
            )
        ).fetchone()
        if challenge_row is None:
            await record_login_attempt(
                conn,
                username="",
                ip_address=client_ip,
                succeeded=False,
                reason="invalid_webauthn_challenge",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired passkey challenge",
            )

        cred_id = str(body.credential.get("id") or body.credential.get("rawId") or "")
        cred_row = await (
            await conn.execute(
                """
                SELECT p.id AS pk_id, p.user_id, p.public_key, p.sign_count, u.username, u.is_active
                FROM passkey_credentials AS p
                JOIN users AS u ON u.id = p.user_id
                WHERE p.credential_id = ? AND u.is_active = 1
                """,
                (cred_id,),
            )
        ).fetchone()
        if cred_row is None or (
            challenge_row["user_id"] is not None
            and int(challenge_row["user_id"]) != int(cred_row["user_id"])
        ):
            await record_login_attempt(
                conn,
                username="",
                ip_address=client_ip,
                succeeded=False,
                reason="unknown_passkey",
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Passkey authentication failed",
            )

        try:
            verified = verify_authentication_response(
                credential=body.credential,
                expected_challenge=base64url_to_bytes(str(challenge_row["challenge"])),
                expected_origin=settings.expected_webauthn_origins(),
                expected_rp_id=settings.rp_id,
                credential_public_key=bytes(cred_row["public_key"]),
                credential_current_sign_count=int(cred_row["sign_count"]),
                require_user_verification=True,
            )
        except (WebAuthnException, ValueError, KeyError, TypeError) as exc:
            await record_login_attempt(
                conn,
                username=str(cred_row["username"]),
                ip_address=client_ip,
                succeeded=False,
                reason="passkey_verify_failed",
                now=now,
            )
            await record_audit(
                conn,
                "auth.passkey_login_failed",
                user_id=int(cred_row["user_id"]),
                username=str(cred_row["username"]),
                ip_address=client_ip,
                status_label="failed",
                detail={"error": str(exc)},
                now=now,
            )
            await conn.commit()
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Passkey authentication failed",
            ) from exc

        await conn.execute(
            "UPDATE passkey_credentials SET sign_count = ?, last_used_at = ? WHERE id = ?",
            (int(verified.new_sign_count), now, int(cred_row["pk_id"])),
        )
        auth_mode = "bearer" if body.client_type == "native" else "cookie"
        await record_login_attempt(
            conn,
            username=str(cred_row["username"]),
            ip_address=client_ip,
            succeeded=True,
            reason=f"passkey_{auth_mode}",
            now=now,
        )
        session_id, raw_token, csrf_token, expires_at = await create_auth_session(
            conn,
            user_id=int(cred_row["user_id"]),
            auth_mode=auth_mode,
            device_name=body.device_name,
            ip_address=client_ip,
            user_agent=user_agent,
            settings=settings,
            now=now,
        )
        await record_audit(
            conn,
            "auth.passkey_login_success",
            user_id=int(cred_row["user_id"]),
            username=str(cred_row["username"]),
            target=session_id,
            ip_address=client_ip,
            detail={"auth_mode": auth_mode},
            now=now,
        )
        await conn.commit()

    return _issue_session_response(
        response=response,
        settings=settings,
        auth_mode=auth_mode,
        session_id=session_id,
        user_id=int(cred_row["user_id"]),
        username=str(cred_row["username"]),
        raw_token=raw_token,
        csrf_token=csrf_token,
        expires_at=expires_at,
    )
