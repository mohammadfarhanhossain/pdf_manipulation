import hashlib
import hmac
import os
import secrets
from datetime import datetime, timedelta, timezone
from typing import Optional

from app.database import get_conn

# Session lifetime in days; env PDFM_SESSION_TTL_DAYS overrides (0 = never expires).
SESSION_TTL_DAYS = int(os.environ.get("PDFM_SESSION_TTL_DAYS", "30"))


def _now_str() -> str:
    # Matches sqlite CURRENT_TIMESTAMP format (UTC, "YYYY-MM-DD HH:MM:SS")
    # so lexicographic string comparison with expires_at is valid.
    return datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S")


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def get_password_hash(password: str) -> str:
    salt = secrets.token_hex(16)
    dk = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt.encode("utf-8"), 100_000)
    return f"pbkdf2_sha256$100000${salt}${dk.hex()}"


def verify_password(plain_password: str, stored_hash: str) -> bool:
    try:
        algo, iterations, salt, dk_hex = stored_hash.split("$")
        # Stored format is "pbkdf2_<hash>$<iters>$<salt>$<dk>"; pbkdf2_hmac
        # needs the bare hash name (e.g. "sha256"), not the "pbkdf2_" prefix.
        hash_name = algo.removeprefix("pbkdf2_")
        dk = hashlib.pbkdf2_hmac(
            hash_name, plain_password.encode("utf-8"), salt.encode("utf-8"), int(iterations)
        )
        return hmac.compare_digest(dk.hex(), dk_hex)
    except Exception:
        return False


def create_user(username: str, password: str) -> Optional[dict]:
    conn = get_conn()
    try:
        existing = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        if existing:
            return None
        # First account on a fresh install becomes admin.
        count = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        cur = conn.execute(
            "INSERT INTO users (username, password_hash, is_admin) VALUES (?, ?, ?) RETURNING id",
            (username, get_password_hash(password), 1 if count == 0 else 0),
        )
        new_id = cur.fetchone()["id"]
        conn.commit()
        return {"id": new_id, "username": username, "is_admin": count == 0}
    finally:
        conn.close()


def authenticate_user(username: str, password: str) -> Optional[dict]:
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id, username, password_hash, is_admin, disabled FROM users WHERE username = ?",
            (username,),
        ).fetchone()
        if not row or row["disabled"]:
            return None
        if not verify_password(password, row["password_hash"]):
            return None
        return {"id": row["id"], "username": row["username"], "is_admin": bool(row["is_admin"])}
    finally:
        conn.close()


def create_session(username: str) -> str:
    token = secrets.token_urlsafe(32)
    if SESSION_TTL_DAYS <= 0:
        expires_at = "9999-12-31 23:59:59"
    else:
        expires_at = (datetime.now(timezone.utc) + timedelta(days=SESSION_TTL_DAYS)).strftime(
            "%Y-%m-%d %H:%M:%S"
        )
    conn = get_conn()
    try:
        conn.execute("DELETE FROM sessions WHERE expires_at <= ?", (_now_str(),))
        conn.execute(
            "INSERT INTO sessions (token_hash, username, expires_at) VALUES (?, ?, ?)",
            (_token_hash(token), username, expires_at),
        )
        conn.commit()
    finally:
        conn.close()
    return token


def get_current_user(token: str | None) -> str | None:
    if not token:
        return None
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT username, expires_at FROM sessions WHERE token_hash = ?",
            (_token_hash(token),),
        ).fetchone()
        if not row:
            return None
        if row["expires_at"] <= _now_str():
            conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
            conn.commit()
            return None
        return row["username"]
    finally:
        conn.close()


def delete_session(token: str) -> None:
    if not token:
        return
    conn = get_conn()
    try:
        conn.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),))
        conn.commit()
    finally:
        conn.close()


def is_admin_user(username: str) -> bool:
    conn = get_conn()
    try:
        row = conn.execute("SELECT is_admin FROM users WHERE username = ?", (username,)).fetchone()
        return bool(row and row["is_admin"])
    finally:
        conn.close()


def get_user_id(username: str) -> int:
    conn = get_conn()
    try:
        row = conn.execute("SELECT id FROM users WHERE username = ?", (username,)).fetchone()
        return row["id"] if row else 0
    finally:
        conn.close()