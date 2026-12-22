"""Zero-trust dual authentication, Argon2id, TOTP, CSRF, and step-up guards."""

from __future__ import annotations

import ctypes
import hashlib
import ipaddress
import json
import re
import secrets
import sys
import time
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from typing import Any

import aiosqlite
import pyotp
from argon2 import PasswordHasher, Type
from argon2.exceptions import InvalidHashError, VerificationError, VerifyMismatchError
from fastapi import Depends, HTTPException, Request, status

from app.config import Settings

COOKIE_NAME_SECURE = "__Host-ah_session"
COOKIE_NAME_DEV = "ah_session"
STEP_UP_TTL_SECONDS = 900
SAFE_HTTP_METHODS = frozenset({"GET", "HEAD", "OPTIONS"})
_TOTP_RE = re.compile(r"^\d{6}$")

_GLIBC_MALLOC_TRIM: Any = None
if sys.platform.startswith("linux"):
    try:
        _libc = ctypes.CDLL("libc.so.6")
        _libc.malloc_trim.argtypes = [ctypes.c_size_t]
        _libc.malloc_trim.restype = ctypes.c_int
        _GLIBC_MALLOC_TRIM = _libc.malloc_trim
    except OSError:
        _GLIBC_MALLOC_TRIM = None


def _release_argon2_arena() -> None:
    if _GLIBC_MALLOC_TRIM is not None:
        try:
            _GLIBC_MALLOC_TRIM(0)
        except OSError:
            pass


_password_hasher = PasswordHasher(type=Type.ID)
# Precomputed dummy Argon2id hash so unknown-username checks still spend hash time.
_DUMMY_PASSWORD_HASH = _password_hasher.hash("dummy-timing-equalizer-value")
_release_argon2_arena()


@dataclass(frozen=True, slots=True)
class Principal:
    """Authenticated caller identity attached to protected requests."""

    user_id: int
    username: str
    auth_mode: str
    csrf_token: str
    last_mfa_at: float
    session_id: str = ""
    totp_required: bool = True


def hash_password(password: str) -> str:
    """Hash a plaintext password using Argon2id."""
    try:
        return _password_hasher.hash(password)
    finally:
        _release_argon2_arena()


def verify_password(stored_hash: str | None, password: str) -> bool:
    """Verify password against stored Argon2id hash with dummy fallback on missing user."""
    target_hash = stored_hash or _DUMMY_PASSWORD_HASH
    try:
        ok = _password_hasher.verify(target_hash, password)
    except (VerifyMismatchError, InvalidHashError, VerificationError):
        return False
    finally:
        _release_argon2_arena()
    return bool(stored_hash) and ok


def verify_totp(secret: str, code: str) -> bool:
    """Verify a 6-digit RFC 6238 TOTP code with +/- 1 step window."""
    cleaned = re.sub(r"\s+", "", code or "")
    if not _TOTP_RE.fullmatch(cleaned) or not secret:
        return False
    return bool(pyotp.TOTP(secret).verify(cleaned, valid_window=1))


def hash_token(raw_token: str) -> str:
    """Return SHA-256 hex digest for opaque session/device tokens."""
    return hashlib.sha256(raw_token.encode("utf-8")).hexdigest()


def session_cookie_name(settings: Settings) -> str:
    """Use __Host- cookie prefix when Secure cookies are active."""
    return COOKIE_NAME_SECURE if settings.secure_cookies else COOKIE_NAME_DEV


def _is_trusted_proxy(host: str, trusted_entries: Sequence[str]) -> bool:
    """Return True if host matches any exact IP or CIDR subnet in trusted_entries."""
    if not host or not trusted_entries:
        return False
    if host in trusted_entries:
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    for entry in trusted_entries:
        token = entry.strip()
        if not token:
            continue
        if "/" in token:
            try:
                net = ipaddress.ip_network(token, strict=False)
            except ValueError:
                continue
            if addr.version == net.version and addr in net:
                return True
        else:
            try:
                if addr == ipaddress.ip_address(token):
                    return True
            except ValueError:
                continue
    return False


def extract_client_ip(request: Request, settings: Settings) -> str:
    """Extract client IP, trusting proxy headers only from configured proxy peers/CIDRs."""
    peer_host = request.client.host if request.client else "unknown"
    if _is_trusted_proxy(peer_host, settings.trusted_proxy_ips):
        real_ip = request.headers.get("x-real-ip", "").strip()
        if real_ip:
            return real_ip
        forwarded_for = request.headers.get("x-forwarded-for", "")
        if forwarded_for:
            hops = [hop.strip() for hop in forwarded_for.split(",") if hop.strip()]
            for hop in reversed(hops):
                if not _is_trusted_proxy(hop, settings.trusted_proxy_ips):
                    return hop
            if hops:
                return hops[0]
    return peer_host


async def record_audit(
    conn: aiosqlite.Connection,
    action: str,
    *,
    user_id: int | None = None,
    username: str = "",
    target: str = "",
    ip_address: str = "",
    status_label: str = "ok",
    detail: dict[str, Any] | None = None,
    now: float | None = None,
) -> None:
    """Persist an entry in the security audit_log table."""
    ts = now if now is not None else time.time()
    await conn.execute(
        """
        INSERT INTO audit_log (user_id, username, action, target, ip_address, status, detail_json, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (
            user_id,
            username,
            action,
            target,
            ip_address,
            status_label,
            json.dumps(detail or {}, separators=(",", ":")),
            ts,
        ),
    )


async def is_locked_out(
    conn: aiosqlite.Connection,
    *,
    username: str,
    ip_address: str,
    settings: Settings,
    now: float | None = None,
) -> bool:
    """Return True when failed attempts for username or IP reach lockout threshold."""
    ts = now if now is not None else time.time()
    cutoff = ts - settings.lockout_window_seconds
    if username:
        cursor = await conn.execute(
            """
            SELECT COUNT(*) FROM login_attempts
            WHERE (username = ? OR ip_address = ?)
              AND succeeded = 0
              AND attempted_at >= ?
            """,
            (username, ip_address, cutoff),
        )
    else:
        cursor = await conn.execute(
            """
            SELECT COUNT(*) FROM login_attempts
            WHERE ip_address = ?
              AND succeeded = 0
              AND attempted_at >= ?
            """,
            (ip_address, cutoff),
        )
    row = await cursor.fetchone()
    count = int(row[0]) if row else 0
    return count >= settings.lockout_max_attempts


async def record_login_attempt(
    conn: aiosqlite.Connection,
    *,
    username: str,
    ip_address: str,
    succeeded: bool,
    reason: str = "",
    now: float | None = None,
) -> None:
    """Record a login attempt for brute-force lockout tracking."""
    ts = now if now is not None else time.time()
    await conn.execute(
        """
        INSERT INTO login_attempts (username, ip_address, succeeded, reason, attempted_at)
        VALUES (?, ?, ?, ?, ?)
        """,
        (username, ip_address, 1 if succeeded else 0, reason, ts),
    )


async def create_auth_session(
    conn: aiosqlite.Connection,
    *,
    user_id: int,
    auth_mode: str,
    device_name: str,
    ip_address: str,
    user_agent: str,
    settings: Settings,
    now: float | None = None,
    ttl_seconds: int | None = None,
) -> tuple[str, str, str, float]:
    """Create a new cookie or bearer session and return (session_id, raw_token, csrf_token, expires_at)."""
    ts = now if now is not None else time.time()
    session_id = uuid.uuid4().hex
    raw_token = secrets.token_urlsafe(32)
    token_hash = hash_token(raw_token)
    csrf_token = secrets.token_urlsafe(32)
    ttl = (
        int(ttl_seconds)
        if ttl_seconds is not None and ttl_seconds > 0
        else (
            settings.native_session_ttl_seconds
            if auth_mode == "bearer"
            else settings.session_ttl_seconds
        )
    )
    expires_at = ts + ttl
    clean_device = device_name.strip() or (
        "Native Device" if auth_mode == "bearer" else "Web Browser"
    )

    await conn.execute(
        """
        INSERT INTO auth_sessions (
            id, user_id, token_hash, csrf_token, auth_mode,
            device_name, ip_address, user_agent,
            last_mfa_at, last_seen_at, expires_at, revoked_at, created_at
        )
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, NULL, ?)
        """,
        (
            session_id,
            user_id,
            token_hash,
            csrf_token,
            auth_mode,
            clean_device[:128],
            ip_address[:64],
            user_agent[:256],
            ts,
            ts,
            expires_at,
            ts,
        ),
    )
    return session_id, raw_token, csrf_token, expires_at


async def require_principal(request: Request) -> Principal:
    """Authenticate caller via Bearer device token or Strict cookie + X-CSRF-Token."""
    settings: Settings = request.app.state.settings
    db = request.app.state.db
    now = time.time()

    auth_header = request.headers.get("authorization")
    if auth_header is not None:
        scheme, _, token = auth_header.partition(" ")
        if scheme.lower() != "bearer" or not token.strip():
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid authorization header",
            )
        expected_mode = "bearer"
        raw_token = token.strip()
    else:
        raw_token = request.cookies.get(session_cookie_name(settings), "")
        if not raw_token:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Authentication required",
            )
        expected_mode = "cookie"

    token_digest = hash_token(raw_token)
    async with db.connect() as conn:
        cursor = await conn.execute(
            """
            SELECT s.id AS session_id, s.user_id, u.username, s.auth_mode,
                   s.csrf_token, s.last_mfa_at, s.last_seen_at
            FROM auth_sessions AS s
            JOIN users AS u ON u.id = s.user_id
            WHERE s.token_hash = ?
              AND s.auth_mode = ?
              AND s.revoked_at IS NULL
              AND s.expires_at > ?
              AND u.is_active = 1
            """,
            (token_digest, expected_mode, now),
        )
        row = await cursor.fetchone()
        if row is None:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Invalid or expired session",
            )

        if expected_mode == "cookie" and request.method.upper() not in SAFE_HTTP_METHODS:
            supplied_csrf = request.headers.get("x-csrf-token", "")
            if not supplied_csrf or not secrets.compare_digest(
                supplied_csrf, row["csrf_token"]
            ):
                raise HTTPException(
                    status_code=status.HTTP_403_FORBIDDEN,
                    detail="CSRF token missing or invalid",
                )

        if now - float(row["last_seen_at"]) > 60.0:
            await conn.execute(
                "UPDATE auth_sessions SET last_seen_at = ? WHERE id = ?",
                (now, row["session_id"]),
            )
            await conn.commit()

    return Principal(
        user_id=int(row["user_id"]),
        username=str(row["username"]),
        auth_mode=str(row["auth_mode"]),
        csrf_token=str(row["csrf_token"]),
        last_mfa_at=float(row["last_mfa_at"]),
        session_id=str(row["session_id"]),
        totp_required=bool(settings.require_totp),
    )


def require_step_up(principal: Principal = Depends(require_principal)) -> Principal:
    """Enforce recent MFA verification (TOTP or Passkey within last 15 minutes)."""
    if not principal.totp_required:
        return principal
    now = time.time()
    if principal.last_mfa_at <= 0 or (now - principal.last_mfa_at) > STEP_UP_TTL_SECONDS:
        raise HTTPException(
            status_code=status.HTTP_403_FORBIDDEN,
            detail="Step-up MFA verification required",
            headers={"X-Step-Up-Required": "true"},
        )
    return principal
