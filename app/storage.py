import http.client
import json
import logging
import os
import urllib.parse
import uuid
from typing import Optional

from app.database import STORAGE_ROOT, get_conn

log = logging.getLogger(__name__)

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


# ---------------------------------------------------------------------------
# Optional Supabase Storage sync: when SUPABASE_URL + SUPABASE_SERVICE_ROLE_KEY
# are set, every local file is also persisted to a Supabase bucket (key =
# "<username>/<stored_name>") so data survives ephemeral-container restarts.
# Local files remain the working copy for path-based engine operations and
# FileResponse streaming; the bucket is the durable copy.
# ---------------------------------------------------------------------------

_SUPABASE_BUCKET = os.environ.get("SUPABASE_STORAGE_BUCKET", "pdfmanipulator")
_supabase_bucket_ready = False


def supabase_enabled() -> bool:
    return bool(os.environ.get("SUPABASE_URL") and os.environ.get("SUPABASE_SERVICE_ROLE_KEY"))


def _sb_key(username: str, stored_name: str) -> str:
    return f"{username}/{stored_name}"


def _sb_conn():
    parsed = urllib.parse.urlparse(os.environ["SUPABASE_URL"])
    return http.client.HTTPSConnection(parsed.netloc, timeout=120)


def _sb_headers(extra=None):
    key = os.environ["SUPABASE_SERVICE_ROLE_KEY"]
    headers = {"apikey": key, "Authorization": f"Bearer {key}"}
    if extra:
        headers.update(extra)
    return headers


def _sb_ensure_bucket() -> None:
    global _supabase_bucket_ready
    if _supabase_bucket_ready:
        return
    conn = _sb_conn()
    try:
        body = json.dumps({"name": _SUPABASE_BUCKET, "public": False}).encode("utf-8")
        conn.request(
            "POST", "/storage/v1/bucket", body=body,
            headers=_sb_headers({"Content-Type": "application/json"}),
        )
        resp = conn.getresponse()
        resp.read()
        # 200 = created, 400/409 = already exists — both fine.
        _supabase_bucket_ready = True
    finally:
        conn.close()


def _sb_put_file(key: str, local_path: str) -> None:
    _sb_ensure_bucket()
    size = os.path.getsize(local_path)
    conn = _sb_conn()
    try:
        with open(local_path, "rb") as f:
            conn.request(
                "PUT",
                f"/storage/v1/object/{_SUPABASE_BUCKET}/{urllib.parse.quote(key)}",
                body=f,
                headers=_sb_headers({
                    "Content-Type": "application/octet-stream",
                    "Content-Length": str(size),
                    "x-upsert": "true",
                }),
            )
            resp = conn.getresponse()
            data = resp.read()
            if resp.status >= 300:
                raise RuntimeError(f"Supabase upload failed HTTP {resp.status}: {data[:200]!r}")
    finally:
        conn.close()


def _sb_download_file(key: str, local_path: str) -> bool:
    conn = _sb_conn()
    try:
        conn.request(
            "GET",
            f"/storage/v1/object/{_SUPABASE_BUCKET}/{urllib.parse.quote(key)}",
            headers=_sb_headers(),
        )
        resp = conn.getresponse()
        if resp.status == 404:
            resp.read()
            return False
        if resp.status >= 300:
            resp.read()
            raise RuntimeError(f"Supabase download failed HTTP {resp.status}")
        os.makedirs(os.path.dirname(local_path), exist_ok=True)
        with open(local_path, "wb") as f:
            while True:
                chunk = resp.read(1024 * 256)
                if not chunk:
                    break
                f.write(chunk)
        return True
    finally:
        conn.close()


def _sb_delete(key: str) -> None:
    conn = _sb_conn()
    try:
        conn.request(
            "DELETE",
            f"/storage/v1/object/{_SUPABASE_BUCKET}/{urllib.parse.quote(key)}",
            headers=_sb_headers(),
        )
        resp = conn.getresponse()
        resp.read()
    finally:
        conn.close()


def sync_file(username: str, stored_name: str) -> None:
    """Upload a local stored file to Supabase (no-op when disabled)."""
    if not supabase_enabled():
        return
    local_path = os.path.join(user_storage_path(username), stored_name)
    if not os.path.isfile(local_path):
        return
    try:
        _sb_put_file(_sb_key(username, stored_name), local_path)
    except Exception as exc:
        log.warning("Supabase sync failed for %s: %s", stored_name, exc)


def ensure_local_copy(username: str, stored_name: str) -> Optional[str]:
    """Return local path, downloading from Supabase first if needed."""
    fpath = os.path.join(user_storage_path(username), stored_name)
    if os.path.isfile(fpath):
        return fpath
    if supabase_enabled():
        try:
            if _sb_download_file(_sb_key(username, stored_name), fpath):
                return fpath
        except Exception as exc:
            log.warning("Supabase download failed for %s: %s", stored_name, exc)
    return None


def save_file(username: str, stored_name: str, data: bytes) -> str:
    fpath = os.path.join(user_storage_path(username), stored_name)
    with open(fpath, "wb") as f:
        f.write(data)
    sync_file(username, stored_name)
    return fpath


def read_file(username: str, stored_name: str) -> Optional[bytes]:
    fpath = ensure_local_copy(username, stored_name)
    if not fpath:
        return None
    with open(fpath, "rb") as f:
        return f.read()


def delete_file(username: str, stored_name: str) -> bool:
    fpath = os.path.join(user_storage_path(username), stored_name)
    existed = os.path.exists(fpath)
    if existed:
        os.remove(fpath)
    if supabase_enabled():
        try:
            _sb_delete(_sb_key(username, stored_name))
            existed = True
        except Exception as exc:
            log.warning("Supabase delete failed for %s: %s", stored_name, exc)
    return existed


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