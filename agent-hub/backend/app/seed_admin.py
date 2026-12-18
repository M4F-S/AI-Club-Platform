"""CLI bootstrapper for creating or resetting the Sovereign Agent Hub admin account."""

from __future__ import annotations

import argparse
import asyncio
import getpass
import os
import sys
import time

import pyotp

from app.auth import hash_password
from app.config import Settings
from app.db import Database


async def seed_admin_user(
    db: Database,
    username: str,
    password: str,
    totp_secret: str | None = None,
    reset_totp: bool = False,
) -> tuple[int, str, str]:
    """Create or update an admin user and return (user_id, totp_secret, otpauth_uri)."""
    clean_user = username.strip()
    if not clean_user:
        raise ValueError("Username cannot be empty")
    if len(password) < 8:
        raise ValueError("Password must be at least 8 characters")

    await db.init()
    now = time.time()
    pw_hash = hash_password(password)

    async with db.connect() as conn:
        existing = await (
            await conn.execute(
                "SELECT id, totp_secret FROM users WHERE username = ?", (clean_user,)
            )
        ).fetchone()

        if existing is None:
            secret = totp_secret.strip() if totp_secret else pyotp.random_base32()
            cursor = await conn.execute(
                """
                INSERT INTO users (username, password_hash, totp_secret, is_active, created_at, updated_at)
                VALUES (?, ?, ?, 1, ?, ?)
                """,
                (clean_user, pw_hash, secret, now, now),
            )
            user_id = int(cursor.lastrowid)
        else:
            user_id = int(existing["id"])
            if totp_secret:
                secret = totp_secret.strip()
            elif reset_totp:
                secret = pyotp.random_base32()
            else:
                secret = str(existing["totp_secret"])
            await conn.execute(
                """
                UPDATE users
                SET password_hash = ?, totp_secret = ?, is_active = 1, updated_at = ?
                WHERE id = ?
                """,
                (pw_hash, secret, now, user_id),
            )
        await conn.commit()

    uri = pyotp.TOTP(secret).provisioning_uri(
        name=clean_user, issuer_name="Sovereign Agent Hub"
    )
    return user_id, secret, uri


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Seed or update a Sovereign Agent Hub admin account."
    )
    parser.add_argument("--username", default="admin", help="Admin username (default: admin)")
    parser.add_argument(
        "--password",
        default=None,
        help="Admin password (or set AGENT_HUB_ADMIN_PASSWORD env var)",
    )
    parser.add_argument(
        "--totp-secret",
        default=None,
        help="Optional Base32 TOTP secret (auto-generated if omitted)",
    )
    parser.add_argument(
        "--reset-totp",
        action="store_true",
        help="Generate a new TOTP secret when updating an existing user",
    )
    parser.add_argument(
        "--db-path",
        default=None,
        help="Override SQLite database path (defaults to Settings.from_env().db_path)",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    args = _build_parser().parse_args(argv)
    settings = Settings.from_env()
    db_path = args.db_path or settings.db_path
    password = args.password or os.environ.get("AGENT_HUB_ADMIN_PASSWORD")
    if not password:
        if not sys.stdin.isatty():
            print(
                "Error: supply --password or AGENT_HUB_ADMIN_PASSWORD in non-interactive mode.",
                file=sys.stderr,
            )
            return 2
        password = getpass.getpass(f"Password for {args.username}: ")
        confirm = getpass.getpass("Confirm password: ")
        if password != confirm:
            print("Error: passwords do not match.", file=sys.stderr)
            return 2

    db = Database(db_path)
    try:
        user_id, secret, uri = asyncio.run(
            seed_admin_user(
                db,
                username=args.username,
                password=password,
                totp_secret=args.totp_secret,
                reset_totp=args.reset_totp,
            )
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 2
    print(f"Seeded admin user '{args.username}' (id={user_id}) at {db.db_path}")
    print(f"TOTP Secret: {secret}")
    print(f"Provisioning URI: {uri}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
