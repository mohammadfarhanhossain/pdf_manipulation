import os
import uuid
from typing import Optional

from app.database import STORAGE_ROOT, get_conn

# Unlimited by default (0 = no cap). Set env vars to re-enable quotas, e.g.
# PDFM_MAX_STORAGE_PER_USER_MB=500 PDFM_MAX_FILES_PER_USER=100
MAX_STORAGE_PER_USER_MB = float(os.environ.get("PDFM_MAX_STORAGE_PER_USER_MB", "0"))
FIFO_MAX_FILES_PER_USER = int(os.environ.get("PDFM_MAX_FILES_PER_USER", "0"))
# Hygiene cap for invisible input-copy orphans only (user outputs are unlimited).
ORPHAN_MAX_FILES = 1000


def user_storage_path(username: str) -> str:
    path = os.path.normpath(os.path.join(STORAGE_ROOT, username))
    if os.path.commonpath([path, STORAGE_ROOT]) != STORAGE_ROOT:
        raise ValueError("Invalid username")
    os.makedirs(path, exist_ok=True)
    return path


def unique_stored_name(username: str, original_name: str, suffix: str) -> str:
    if "." in original_name:
        base, ext = original_name.rsplit(".", 1)
    else:
        base, ext = original_name, "pdf"
    ext = "".join(c for c in ext.lower() if c.isalnum())[:10] or "pdf"
    safe_base = "".join(c for c in base if c.isascii() and (c.isalnum() or c in ("-", "_")))[:60] or "file"
    return f"{username}_{safe_base}_{suffix}_{uuid.uuid4().hex[:12]}.{ext}"


def save_file(username: str, stored_name: str, data: bytes) -> str:
    fpath = os.path.join(user_storage_path(username), stored_name)
    with open(fpath, "wb") as f:
        f.write(data)
    return fpath


def read_file(username: str, stored_name: str) -> Optional[bytes]:
    fpath = os.path.join(user_storage_path(username), stored_name)
    if not os.path.exists(fpath):
        return None
    with open(fpath, "rb") as f:
        return f.read()


def delete_file(username: str, stored_name: str) -> bool:
    fpath = os.path.join(user_storage_path(username), stored_name)
    if os.path.exists(fpath):
        os.remove(fpath)
        return True
    return False


def user_storage_used_mb(username: str) -> float:
    total = 0
    fpath = user_storage_path(username)
    if not os.path.exists(fpath):
        return 0.0
    for f in os.listdir(fpath):
        fp = os.path.join(fpath, f)
        if os.path.isfile(fp):
            total += os.path.getsize(fp)
    return total / (1024 * 1024)


def fifo_cleanup(username: str, current_job_id: int | None = None) -> None:
    conn = get_conn()
    try:
        while MAX_STORAGE_PER_USER_MB > 0 and user_storage_used_mb(username) > MAX_STORAGE_PER_USER_MB:
            row = conn.execute(
                "SELECT id, stored_name FROM file_jobs WHERE username = ? AND id != ? ORDER BY created_at ASC LIMIT 1",
                (username, current_job_id or 0),
            ).fetchone()
            if not row:
                break
            delete_file(username, row["stored_name"])
            conn.execute("DELETE FROM file_jobs WHERE id = ?", (row["id"],))
            conn.commit()

        rows = conn.execute(
            "SELECT id, stored_name FROM file_jobs WHERE username = ? AND id != ? ORDER BY created_at ASC",
            (username, current_job_id or 0),
        ).fetchall()
        while FIFO_MAX_FILES_PER_USER > 0 and len(rows) > FIFO_MAX_FILES_PER_USER:
            row = rows.pop(0)
            delete_file(username, row["stored_name"])
            conn.execute("DELETE FROM file_jobs WHERE id = ?", (row["id"],))
            conn.commit()

        # Purge orphan files: endpoints save input copies that have no
        # file_jobs row, so they would otherwise accumulate forever.
        # Delete oldest-first beyond the per-user file caps.
        referenced = {
            r["stored_name"]
            for r in conn.execute(
                "SELECT stored_name FROM file_jobs WHERE username = ?", (username,)
            )
        }
        orphans = []
        dirpath = user_storage_path(username)
        for fname in os.listdir(dirpath):
            fpath = os.path.join(dirpath, fname)
            if os.path.isfile(fpath) and fname not in referenced:
                orphans.append((os.path.getmtime(fpath), fname))
        orphans.sort()
        while len(orphans) > ORPHAN_MAX_FILES:
            _, fname = orphans.pop(0)
            delete_file(username, fname)
        while MAX_STORAGE_PER_USER_MB > 0 and orphans and user_storage_used_mb(username) > MAX_STORAGE_PER_USER_MB:
            _, fname = orphans.pop(0)
            delete_file(username, fname)
    finally:
        conn.close()