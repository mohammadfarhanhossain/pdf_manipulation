import asyncio
import logging
import os
import re
import shutil
import time
from contextlib import asynccontextmanager
from typing import List

from fastapi import Depends, FastAPI, File, Form, HTTPException, UploadFile, status
from fastapi.responses import FileResponse, JSONResponse, Response, StreamingResponse
from fastapi.staticfiles import StaticFiles
from fastapi.middleware.cors import CORSMiddleware
from fastapi.security import OAuth2PasswordBearer

from app import pdf_engine
from app.auth import (
    authenticate_user,
    create_session,
    is_admin_user,
    get_password_hash,
    create_user,
    delete_session,
    get_current_user,
    get_user_id,
)
from app.database import STORAGE_ROOT, get_conn, init_db
from app.storage import (
    delete_file,
    ensure_local_copy,
    fifo_cleanup,
    save_file,
    sync_file,
    unique_stored_name,
    user_storage_path,
    user_storage_used_mb,
)

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
log = logging.getLogger("pdfmanip")

@asynccontextmanager
async def lifespan(_app: FastAPI):
    init_db()
    yield


app = FastAPI(title="PDF Manipulator — Multi-User", version="2.0.0", lifespan=lifespan)


class ConcurrencyLimitMiddleware:
    """Optional bound on simultaneous heavy PDF operations (memory safety).

    Disabled by default (unlimited, per owner preference): set
    PDFM_MAX_CONCURRENT_OPS=N (>0) to cap parallelism; excess heavy POSTs
    then wait up to PDFM_OP_WAIT_SECONDS (default 120), then get HTTP 429.
    """

    EXCLUDED_PATHS = {"/api/login", "/api/register", "/api/logout"}

    def __init__(self, app):
        self.app = app
        limit = int(os.environ.get("PDFM_MAX_CONCURRENT_OPS", "0"))
        self.limit = max(0, limit)
        self.semaphore = asyncio.Semaphore(self.limit) if self.limit > 0 else None
        self.wait_seconds = float(os.environ.get("PDFM_OP_WAIT_SECONDS", "120"))

    async def __call__(self, scope, receive, send):
        path = scope.get("path", "")
        if (
            self.semaphore is None
            or scope.get("type") != "http"
            or scope.get("method") != "POST"
            or not path.startswith("/api/")
            or path in self.EXCLUDED_PATHS
        ):
            await self.app(scope, receive, send)
            return
        try:
            await asyncio.wait_for(self.semaphore.acquire(), timeout=self.wait_seconds)
        except asyncio.TimeoutError:
            body = b'{"detail":"Server is busy processing other requests. Please retry shortly."}'
            await send({
                "type": "http.response.start",
                "status": 429,
                "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())],
            })
            await send({"type": "http.response.body", "body": body})
            return
        try:
            await self.app(scope, receive, send)
        finally:
            self.semaphore.release()


# Added before CORS so CORS headers also apply to limiter 429 responses.
app.add_middleware(ConcurrencyLimitMiddleware)

_EXTRA_ORIGINS = [o.strip() for o in os.environ.get("PDFM_EXTRA_ORIGINS", "").split(",") if o.strip()]

app.add_middleware(
    CORSMiddleware,
    # Local/LAN use only (see SECURITY BOUNDARY note below): allow http/https
    # origins on localhost and private LAN addresses, on any port, plus any
    # explicit origins from PDFM_EXTRA_ORIGINS (comma-separated, e.g. a
    # tunnel hostname). Not a public API.
    allow_origins=_EXTRA_ORIGINS,
    allow_origin_regex=(
        r"https?://(localhost|127\.0\.0\.1|192\.168\.\d{1,3}\.\d{1,3}"
        r"|10\.\d{1,3}\.\d{1,3}|172\.(1[6-9]|2\d|3[01])\.\d{1,3}\.\d{1,3})(:\d+)?"
    ),
    allow_methods=["*"],
    allow_headers=["*"],
)

oauth2_scheme = OAuth2PasswordBearer(tokenUrl="/api/login", auto_error=False)

# Login throttling (per-process): 5 failures / 10 min per username -> HTTP 429.
_LOGIN_FAILS: dict[str, list[float]] = {}
_LOGIN_MAX_FAILS = 5
_LOGIN_WINDOW_SECONDS = 600


def _login_throttled(username: str) -> bool:
    now = time.time()
    fails = [t for t in _LOGIN_FAILS.get(username.lower(), []) if now - t < _LOGIN_WINDOW_SECONDS]
    _LOGIN_FAILS[username.lower()] = fails
    return len(fails) >= _LOGIN_MAX_FAILS


def _record_login_fail(username: str) -> None:
    _LOGIN_FAILS.setdefault(username.lower(), []).append(time.time())

def require_user(token: str | None = Depends(oauth2_scheme)) -> str:
    username = get_current_user(token)
    if not username:
        raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="Not authenticated")
    return username


def require_admin(username: str = Depends(require_user)) -> str:
    if not is_admin_user(username):
        raise HTTPException(status_code=403, detail="Admin access required")
    return username

# SECURITY BOUNDARY: Bind to localhost/LAN only. No public internet without additional hardening.


STATIC_DIR = os.path.join(os.path.dirname(os.path.dirname(__file__)), "static")
os.makedirs(STATIC_DIR, exist_ok=True)
app.mount("/static", StaticFiles(directory=STATIC_DIR), name="static")


def _download_response(data: bytes, filename: str, media_type: str) -> Response:
    # RFC 5987 encoding: ASCII fallback in filename= plus full UTF-8 name in
    # filename*= (raw non-ASCII in a header crashes latin-1 encoding -> 500).
    from urllib.parse import quote

    ascii_fallback = "".join(c if 32 <= ord(c) < 127 and c not in '"\\' else "_" for c in filename) or "download"
    encoded = quote(filename, safe="")
    return Response(
        content=data,
        media_type=media_type,
        headers={
            "Content-Disposition": (
                f"attachment; filename=\"{ascii_fallback}\"; filename*=UTF-8''{encoded}"
            )
        },
    )


def _log_error(label: str, exc: Exception) -> None:
    log.exception("%s failed: %s", label, exc)


def _error_detail(exc: Exception) -> str:
    """Client-facing error text: keep deliberate user errors, hide internals."""
    if isinstance(exc, ValueError):
        return str(exc)
    return "Processing failed. Please check the file and try again."

def _record_job(username: str, original_name: str, stored_out: str, action: str) -> None:
    """Persist a finished job (raw sqlite) and run FIFO storage cleanup."""
    conn = get_conn()
    try:
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, original_name, stored_out, os.path.join(user_storage_path(username), stored_out), action),
        )
        conn.commit()
        row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = row["id"] if row else 0
    finally:
        conn.close()
    fifo_cleanup(username, current_job_id=job_id)


def _spool_upload(username: str, upload: UploadFile, suffix: str = "input"):
    """Stream an upload straight to the user's storage dir (no RAM copy).

    Returns (stored_name, absolute_path). Used by heavy tools so arbitrarily
    large files are processed from disk instead of being held in memory.
    """
    stored = unique_stored_name(username, upload.filename or "input.pdf", suffix)
    dest = os.path.join(user_storage_path(username), stored)
    with open(dest, "wb") as out:
        shutil.copyfileobj(upload.file, out, length=1024 * 1024)
    return stored, dest


def _file_download(path: str, filename: str, media_type: str) -> FileResponse:
    """Stream a stored output file as a download (constant memory)."""
    return FileResponse(path, media_type=media_type, filename=filename)


@app.get("/")
def index():
    # no-cache so UI fixes reach browsers immediately instead of serving stale JS.
    return FileResponse(os.path.join(STATIC_DIR, "index.html"), headers={"Cache-Control": "no-cache"})


@app.get("/api/health")
def health():
    checks = {"database": False, "storage": False}
    try:
        conn = get_conn()
        try:
            conn.execute("SELECT 1").fetchone()
            checks["database"] = True
        finally:
            conn.close()
    except Exception as e:
        log.warning("health database check failed: %s", e)
    try:
        checks["storage"] = os.path.isdir(STORAGE_ROOT) and os.access(STORAGE_ROOT, os.W_OK)
    except Exception as e:
        log.warning("health storage check failed: %s", e)
    ok = all(checks.values())
    return JSONResponse(
        {"status": "ok" if ok else "degraded", "engine": "python-local-multiuser", "checks": checks},
        status_code=200 if ok else 503,
    )


@app.post("/api/register")
def register(username: str = Form(...), password: str = Form(...)):
    # Username becomes a storage directory name; reject path separators/traversal.
    if not re.fullmatch(r"[A-Za-z0-9_.\-]{3,64}", username) or username in {".", ".."}:
        raise HTTPException(
            status_code=400,
            detail="Username must be 3-64 chars: letters, digits, '.', '_' or '-'",
        )
    if len(password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    user = create_user(username, password)
    if not user:
        raise HTTPException(status_code=400, detail="Username already exists")
    user_storage_path(username)
    return {"status": "registered", "username": username, "is_admin": bool(user.get("is_admin"))}


@app.post("/api/login")
def login(username: str = Form(...), password: str = Form(...)):
    if _login_throttled(username):
        raise HTTPException(
            status_code=429,
            detail="Too many failed login attempts. Please wait a few minutes and try again.",
        )
    user = authenticate_user(username, password)
    if not user:
        _record_login_fail(username)
        raise HTTPException(status_code=400, detail="Invalid credentials")
    _LOGIN_FAILS.pop(username.lower(), None)
    token = create_session(username)
    return {"status": "ok", "token": token, "username": username, "is_admin": bool(user.get("is_admin"))}


@app.post("/api/logout")
def logout(token: str | None = Depends(oauth2_scheme)):
    if token:
        delete_session(token)
    return {"status": "logged out"}


@app.post("/api/change-password")
def change_password(
    current_password: str = Form(...),
    new_password: str = Form(...),
    username: str = Depends(require_user),
):
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    if not authenticate_user(username, current_password):
        raise HTTPException(status_code=400, detail="Current password is incorrect")
    conn = get_conn()
    try:
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE username = ?",
            (get_password_hash(new_password), username),
        )
        # Invalidate every existing session; caller gets a fresh token below.
        conn.execute("DELETE FROM sessions WHERE username = ?", (username,))
        conn.commit()
    finally:
        conn.close()
    token = create_session(username)
    return {"status": "password changed", "token": token, "username": username}


@app.get("/api/admin/stats")
def admin_stats(admin: str = Depends(require_admin)):
    conn = get_conn()
    try:
        total_users = conn.execute("SELECT COUNT(*) AS n FROM users").fetchone()["n"]
        total_files = conn.execute("SELECT COUNT(*) AS n FROM file_jobs").fetchone()["n"]
        by_action = [
            {"action": r["action"], "count": r["n"]}
            for r in conn.execute(
                "SELECT action, COUNT(*) AS n FROM file_jobs GROUP BY action ORDER BY n DESC LIMIT 10"
            )
        ]
        recent = [
            {"username": r["username"], "action": r["action"], "original_name": r["original_name"],
             "created_at": r["created_at"]}
            for r in conn.execute(
                "SELECT username, action, original_name, created_at FROM file_jobs ORDER BY id DESC LIMIT 10"
            )
        ]
    finally:
        conn.close()
    total_bytes = 0
    if os.path.isdir(STORAGE_ROOT):
        for root, _dirs, files in os.walk(STORAGE_ROOT):
            for fname in files:
                try:
                    total_bytes += os.path.getsize(os.path.join(root, fname))
                except OSError:
                    pass
    return {
        "total_users": total_users,
        "total_files": total_files,
        "total_storage_mb": round(total_bytes / (1024 * 1024), 2),
        "jobs_by_action": by_action,
        "recent_jobs": recent,
    }


@app.get("/api/admin/users")
def admin_list_users(admin: str = Depends(require_admin)):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT u.username, u.is_admin, u.disabled, u.created_at, "
            "COUNT(f.id) AS file_count FROM users u "
            "LEFT JOIN file_jobs f ON f.username = u.username "
            "GROUP BY u.username ORDER BY u.id"
        ).fetchall()
    finally:
        conn.close()
    users = []
    for r in rows:
        users.append({
            "username": r["username"],
            "is_admin": bool(r["is_admin"]),
            "disabled": bool(r["disabled"]),
            "created_at": r["created_at"],
            "file_count": r["file_count"],
            "storage_used_mb": round(user_storage_used_mb(r["username"]), 2)
            if os.path.isdir(os.path.join(STORAGE_ROOT, r["username"])) else 0.0,
        })
    return {"users": users}


def _admin_target_user(target: str):
    conn = get_conn()
    row = conn.execute("SELECT username, is_admin, disabled FROM users WHERE username = ?", (target,)).fetchone()
    return conn, row


@app.post("/api/admin/users/{target}/disable")
def admin_disable_user(target: str, admin: str = Depends(require_admin)):
    if target == admin:
        raise HTTPException(status_code=400, detail="You cannot disable your own account.")
    conn, row = _admin_target_user(target)
    try:
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute("UPDATE users SET disabled = 1 WHERE username = ?", (target,))
        conn.execute("DELETE FROM sessions WHERE username = ?", (target,))
        conn.commit()
    finally:
        conn.close()
    return {"status": "disabled", "username": target}


@app.post("/api/admin/users/{target}/enable")
def admin_enable_user(target: str, admin: str = Depends(require_admin)):
    conn, row = _admin_target_user(target)
    try:
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute("UPDATE users SET disabled = 0 WHERE username = ?", (target,))
        conn.commit()
    finally:
        conn.close()
    return {"status": "enabled", "username": target}


@app.post("/api/admin/users/{target}/reset-password")
def admin_reset_password(
    target: str, new_password: str = Form(...), admin: str = Depends(require_admin)
):
    if len(new_password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    conn, row = _admin_target_user(target)
    try:
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        conn.execute(
            "UPDATE users SET password_hash = ? WHERE username = ?",
            (get_password_hash(new_password), target),
        )
        conn.execute("DELETE FROM sessions WHERE username = ?", (target,))
        conn.commit()
    finally:
        conn.close()
    return {"status": "password reset", "username": target}


@app.delete("/api/admin/users/{target}")
def admin_delete_user(target: str, admin: str = Depends(require_admin)):
    if target == admin:
        raise HTTPException(status_code=400, detail="You cannot delete your own account.")
    conn, row = _admin_target_user(target)
    try:
        if not row:
            raise HTTPException(status_code=404, detail="User not found")
        if row["is_admin"]:
            admins = conn.execute("SELECT COUNT(*) AS n FROM users WHERE is_admin = 1").fetchone()["n"]
            if admins <= 1:
                raise HTTPException(status_code=400, detail="Cannot delete the last admin account.")
        conn.execute("DELETE FROM sessions WHERE username = ?", (target,))
        conn.execute("DELETE FROM chat_messages WHERE session_id IN (SELECT id FROM chat_sessions WHERE username = ?)", (target,))
        conn.execute("DELETE FROM chat_sessions WHERE username = ?", (target,))
        conn.execute("DELETE FROM file_jobs WHERE username = ?", (target,))
        conn.execute("DELETE FROM users WHERE username = ?", (target,))
        conn.commit()
    finally:
        conn.close()
    shutil.rmtree(os.path.join(STORAGE_ROOT, target), ignore_errors=True)
    return {"status": "deleted", "username": target}


@app.post("/api/pdf-info")
def pdf_info(file: UploadFile = File(...), username: str = Depends(require_user)):
    conn = get_conn()
    try:
        stored_in, in_path = _spool_upload(username, file)
        info = pdf_engine.get_pdf_info(in_path, max_thumbs=int(os.environ.get("PDFM_MAX_THUMBS", "200")))
        sync_file(username, stored_in)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "input.pdf", stored_in, os.path.join(user_storage_path(username), stored_in), "pdf-info"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_in,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return JSONResponse(info)
    except Exception as e:
        _log_error("pdf-info", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/merge")
def merge(files: List[UploadFile] = File(...), username: str = Depends(require_user)):
    if len(files) < 2:
        raise HTTPException(status_code=400, detail="Please upload at least 2 PDF files.")
    conn = get_conn()
    try:
        paths = [_spool_upload(username, f)[1] for f in files]
        stored_out = unique_stored_name(username, files[0].filename or "merged.pdf", "merged")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.merge_pdfs_path(paths, out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, files[0].filename or "merged.pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "merge"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("merge", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/split")
def split(
    file: UploadFile = File(...),
    mode: str = Form("all"),
    ranges: str = Form(""),
    every_n: int = Form(1),
    username: str = Depends(require_user),
):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        import uuid as _uuid

        tmp_path = os.path.join(user_storage_path(username), f".tmp_{_uuid.uuid4().hex}")
        produced_path, fname, mtype = pdf_engine.split_pdf(in_path, mode=mode, ranges=ranges, every_n=every_n, out_path=tmp_path)
        stored_out = unique_stored_name(username, fname, "split")
        out_path = os.path.join(user_storage_path(username), stored_out)
        os.replace(produced_path, out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "split.pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "split"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, mtype)
    except Exception as e:
        _log_error("split", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/organize")
def organize(
    file: UploadFile = File(...),
    page_order: str = Form(...),
    username: str = Depends(require_user),
):
    conn = get_conn()
    try:
        order = [int(x.strip()) for x in page_order.split(",") if x.strip()]
        if not order:
            raise ValueError("Page order cannot be empty.")
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "organized.pdf", "organized")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.organize_pdf(in_path, order, out_path=out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "organized.pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "organize"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("organize", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/compress")
def compress(file: UploadFile = File(...), level: str = Form("medium"), username: str = Depends(require_user)):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "compressed.pdf", "compressed")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.compress_pdf_path(in_path, out_path, level=level)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "compressed.pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "compress"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("compress", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/rotate")
def rotate(
    file: UploadFile = File(...),
    angle: int = Form(90),
    pages: str = Form(""),
    username: str = Depends(require_user),
):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "rotated.pdf", "rotated")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.rotate_pdf(in_path, angle=angle, pages=pages, out_path=out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "rotated.pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "rotate"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("rotate", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/pdf-to-images")
def pdf_to_images(
    file: UploadFile = File(...),
    fmt: str = Form("jpg"),
    dpi: int = Form(150),
    username: str = Depends(require_user),
):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        import uuid as _uuid

        tmp_base = os.path.join(user_storage_path(username), f".tmp_{_uuid.uuid4().hex}")
        produced_path, fname, mtype = pdf_engine.pdf_to_images_path(in_path, tmp_base, fmt=fmt, dpi=dpi)
        stored_out = unique_stored_name(username, fname, "images")
        out_path = os.path.join(user_storage_path(username), stored_out)
        os.replace(produced_path, out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, file.filename or "images.zip", stored_out, os.path.join(user_storage_path(username), stored_out), "pdf-to-images"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, mtype)
    except Exception as e:
        _log_error("pdf-to-images", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/images-to-pdf")
def images_to_pdf(
    files: List[UploadFile] = File(...),
    page_size: str = Form("fit"),
    orientation: str = Form("portrait"),
    username: str = Depends(require_user),
):
    conn = get_conn()
    try:
        paths = [_spool_upload(username, f)[1] for f in files]
        stored_out = unique_stored_name(username, os.path.splitext(files[0].filename or "images_converted.pdf")[0] + ".pdf", "images-to-pdf")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.images_to_pdf(paths, page_size=page_size, orientation=orientation, out_path=out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, os.path.splitext(files[0].filename or "images_converted.pdf")[0] + ".pdf", stored_out, os.path.join(user_storage_path(username), stored_out), "images-to-pdf"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("images-to-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/pdf-to-word")
def pdf_to_word(file: UploadFile = File(...), username: str = Depends(require_user)):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, os.path.splitext(file.filename or "converted.docx")[0] + ".docx", "pdf-to-word")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.pdf_to_word(in_path, out_path=out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, os.path.splitext(file.filename or "converted.docx")[0] + ".docx", stored_out, os.path.join(user_storage_path(username), stored_out), "pdf-to-word"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/vnd.openxmlformats-officedocument.wordprocessingml.document")
    except Exception as e:
        _log_error("pdf-to-word", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/pdf-to-excel")
def pdf_to_excel(file: UploadFile = File(...), username: str = Depends(require_user)):
    conn = get_conn()
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, os.path.splitext(file.filename or "extracted.xlsx")[0] + ".xlsx", "pdf-to-excel")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.pdf_to_excel(in_path, out_path=out_path)
        sync_file(username, stored_out)
        uid = get_user_id(username)
        conn.execute(
            "INSERT INTO file_jobs (owner_id, username, original_name, stored_name, file_path, action) VALUES (?, ?, ?, ?, ?, ?)",
            (uid, username, os.path.splitext(file.filename or "extracted.xlsx")[0] + ".xlsx", stored_out, os.path.join(user_storage_path(username), stored_out), "pdf-to-excel"),
        )
        conn.commit()
        job_row = conn.execute("SELECT id FROM file_jobs WHERE stored_name = ?", (stored_out,)).fetchone()
        job_id = job_row["id"] if job_row else 0
        fifo_cleanup(username, current_job_id=job_id)
        return _file_download(out_path, stored_out, "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet")
    except Exception as e:
        _log_error("pdf-to-excel", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    finally:
        conn.close()


@app.post("/api/pdf-to-text")
def pdf_to_text(file: UploadFile = File(...), as_html: bool = Form(False), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        import uuid as _uuid

        tmp_path = os.path.join(user_storage_path(username), f".tmp_{_uuid.uuid4().hex}")
        produced_path, fname, mtype = pdf_engine.pdf_to_text(in_path, as_html=as_html, out_path=tmp_path)
        stored_out = unique_stored_name(username, fname, "pdf-to-text")
        out_path = os.path.join(user_storage_path(username), stored_out)
        os.replace(produced_path, out_path)
        sync_file(username, stored_out)
        _record_job(username, fname, stored_out, "pdf-to-text")
        return _file_download(out_path, stored_out, mtype)
    except Exception as e:
        _log_error("pdf-to-text", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/doc-to-pdf")
def doc_to_pdf(file: UploadFile = File(...), username: str = Depends(require_user)):
    try:
        data = file.file.read()
        save_file(username, unique_stored_name(username, file.filename or "document.txt", "input"), data)
        result = pdf_engine.text_or_docx_to_pdf(data, file.filename or "document.txt")
        stored_out = unique_stored_name(username, os.path.splitext(file.filename or "converted.pdf")[0] + ".pdf", "doc-to-pdf")
        save_file(username, stored_out, result)
        _record_job(username, os.path.splitext(file.filename or "converted.pdf")[0] + ".pdf", stored_out, "doc-to-pdf")
        return _download_response(result, stored_out, "application/pdf")
    except Exception as e:
        _log_error("doc-to-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/watermark")
def watermark(
    file: UploadFile = File(...),
    text: str = Form("CONFIDENTIAL"),
    opacity: float = Form(0.25),
    font_size: int = Form(48),
    angle: int = Form(0),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "watermarked.pdf", "watermark")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.watermark_pdf(
            in_path, text=text, opacity=opacity, font_size=font_size, angle=angle, out_path=out_path
        )
        sync_file(username, stored_out)
        _record_job(username, file.filename or "watermarked.pdf", stored_out, "watermark")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("watermark", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/add-text")
def add_text(
    file: UploadFile = File(...),
    text: str = Form("OVERLAY"),
    x: float = Form(100),
    y: float = Form(100),
    font_size: int = Form(12),
    pages: str = Form(""),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "text_overlay.pdf", "add-text")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.add_text_overlay(
            in_path, text=text, x=x, y=y, font_size=font_size, pages=pages, out_path=out_path
        )
        sync_file(username, stored_out)
        _record_job(username, file.filename or "text_overlay.pdf", stored_out, "add-text")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("add-text", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/page-numbers")
def page_numbers(
    file: UploadFile = File(...),
    position: str = Form("bottom-center"),
    start_num: int = Form(1),
    fmt: str = Form("{n} / {total}"),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "numbered.pdf", "page-numbers")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.add_page_numbers(in_path, position=position, start_num=start_num, fmt=fmt, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "numbered.pdf", stored_out, "page-numbers")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("page-numbers", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/protect")
def protect(file: UploadFile = File(...), password: str = Form(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "protected.pdf", "protect")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.protect_pdf(in_path, password=password, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "protected.pdf", stored_out, "protect")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("protect", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/unlock")
def unlock(file: UploadFile = File(...), password: str = Form(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "unlocked.pdf", "unlock")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.unlock_pdf(in_path, password=password, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "unlocked.pdf", stored_out, "unlock")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("unlock", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/repair")
def repair(file: UploadFile = File(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "repaired.pdf", "repair")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.repair_pdf(in_path, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "repaired.pdf", stored_out, "repair")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("repair", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/extract-images")
def extract_images(file: UploadFile = File(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, os.path.splitext(file.filename or "extracted_images.zip")[0] + ".zip", "extract-images")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.extract_images(in_path, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, os.path.splitext(file.filename or "extracted_images.zip")[0] + ".zip", stored_out, "extract-images")
        return _file_download(out_path, stored_out, "application/zip")
    except Exception as e:
        _log_error("extract-images", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/crop")
def crop(
    file: UploadFile = File(...),
    top: float = Form(0),
    right: float = Form(0),
    bottom: float = Form(0),
    left: float = Form(0),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "cropped.pdf", "crop")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.crop_pdf(in_path, top=top, right=right, bottom=bottom, left=left, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "cropped.pdf", stored_out, "crop")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("crop", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/ocr")
def ocr(file: UploadFile = File(...), lang: str = Form("eng"), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        import uuid as _uuid

        tmp_path = os.path.join(user_storage_path(username), f".tmp_{_uuid.uuid4().hex}")
        produced_path, fname, mtype = pdf_engine.ocr_pdf(in_path, lang=lang, out_path=tmp_path)
        stored_out = unique_stored_name(username, fname, "ocr")
        out_path = os.path.join(user_storage_path(username), stored_out)
        os.replace(produced_path, out_path)
        sync_file(username, stored_out)
        _record_job(username, fname, stored_out, "ocr")
        return _file_download(out_path, stored_out, mtype)
    except Exception as e:
        _log_error("ocr", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/ocr-pdf")
def ocr_to_searchable_pdf(
    file: UploadFile = File(...),
    lang: str = Form("eng"),
    username: str = Depends(require_user),
):
    """OCR scanned pages and return a searchable PDF (invisible text layer)."""
    try:
        _stored_in, in_path = _spool_upload(username, file)
        out_name = os.path.splitext(file.filename or "searchable.pdf")[0] + ".pdf"
        stored_out = unique_stored_name(username, out_name, "ocr-pdf")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.ocr_pdf_to_searchable_pdf(in_path, lang=lang, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, out_name, stored_out, "ocr-pdf")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("ocr-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/image-resize")
def image_resize(
    file: UploadFile = File(...),
    width: int = Form(0),
    height: int = Form(0),
    fmt: str = Form("jpg"),
    quality: int = Form(85),
    username: str = Depends(require_user),
):
    try:
        data = file.file.read()
        save_file(username, unique_stored_name(username, file.filename or "input.jpg", "input"), data)
        out, fname, mtype = pdf_engine.resize_image(data, width=width, height=height, fmt=fmt, quality=quality)
        stored_out = unique_stored_name(username, fname, "image-resize")
        save_file(username, stored_out, out)
        _record_job(username, fname, stored_out, "image-resize")
        return _download_response(out, stored_out, mtype)
    except Exception as e:
        _log_error("image-resize", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/office-to-pdf")
def office_to_pdf_endpoint(file: UploadFile = File(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        out_name = os.path.splitext(file.filename or "converted.pdf")[0] + ".pdf"
        stored_out = unique_stored_name(username, out_name, "office-to-pdf")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.office_to_pdf(in_path, file.filename or "input.pptx", out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, out_name, stored_out, "office-to-pdf")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("office-to-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/summarize-pdf")
def summarize_pdf_endpoint(
    file: UploadFile = File(...),
    max_sentences: int = Form(5),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        out, fname, mtype = pdf_engine.summarize_pdf(in_path, max_sentences=max_sentences)
        stored_out = unique_stored_name(username, fname, "summarize-pdf")
        out_path = os.path.join(user_storage_path(username), stored_out)
        save_file(username, stored_out, out)
        _record_job(username, fname, stored_out, "summarize-pdf")
        return _file_download(out_path, stored_out, mtype)
    except Exception as e:
        _log_error("summarize-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


def _owned_stored_file(username: str, stored_name: str):
    """Return (abs_path, original_name) iff the user owns this stored file."""
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT original_name FROM file_jobs WHERE username = ? AND stored_name = ?",
            (username, stored_name),
        ).fetchone()
    finally:
        conn.close()
    if not row:
        return None, None
    fpath = ensure_local_copy(username, stored_name)
    if not fpath:
        return None, None
    return fpath, row["original_name"]


@app.post("/api/chat-pdf/upload")
def chat_upload(file: UploadFile = File(...), username: str = Depends(require_user)):
    """Upload a PDF once and build its persistent RAG index.

    The upload is streamed to disk (no whole-file RAM load) and the PDF is
    opened by path (memory-mapped), so very large files are fine. Returns
    {doc_id, page_count, chunk_count}; pass doc_id to /api/chat-pdf after.
    """
    try:
        stored_in = unique_stored_name(username, file.filename or "input.pdf", "input")
        dest = os.path.join(user_storage_path(username), stored_in)
        with open(dest, "wb") as out:
            shutil.copyfileobj(file.file, out, length=1024 * 1024)
        index, page_count, chunk_count = pdf_engine.build_chat_index_from_pdf(dest, is_path=True)
        index_path = dest + ".index.json"
        pdf_engine.save_chat_index(index_path, index)
        pdf_engine.cache_chat_index(index_path, index)
        sync_file(username, stored_in)
        sync_file(username, stored_in + ".index.json")
        _record_job(username, file.filename or stored_in, stored_in, "chat-upload")
        return {"doc_id": stored_in, "page_count": page_count, "chunk_count": chunk_count}
    except Exception as e:
        _log_error("chat-upload", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/chat-pdf")
def chat_pdf(
    file: UploadFile = File(None),
    doc_id: str = Form(""),
    question: str = Form(...),
    history: str = Form("[]"),
    username: str = Depends(require_user),
):
    """RAG Q&A over a PDF. Provide either a previously uploaded doc_id
    (fast path for large files) or a fresh PDF upload (stateless).
    Returns JSON {answer, sources, mode} and stores a transcript .txt."""
    import json as _json

    try:
        history_list = []
        try:
            parsed = _json.loads(history) if history else []
            if isinstance(parsed, list):
                history_list = parsed
        except Exception:
            history_list = []

        if doc_id:
            # doc_id may be comma-separated for multi-document chat.
            doc_ids = [d.strip() for d in doc_id.split(",") if d.strip()]
            labeled_indexes = []
            for one_id in doc_ids:
                pdf_path, orig_name = _owned_stored_file(username, one_id)
                if not pdf_path:
                    raise HTTPException(status_code=404, detail="Indexed document not found. Please upload the PDF again.")
                index_path = pdf_path + ".index.json"
                if os.path.isfile(index_path):
                    index = pdf_engine.load_chat_index(index_path)
                else:
                    index, _, _ = pdf_engine.build_chat_index_from_pdf(pdf_path, is_path=True)
                    pdf_engine.save_chat_index(index_path, index)
                    pdf_engine.cache_chat_index(index_path, index)
                    sync_file(username, one_id + ".index.json")
                labeled_indexes.append((orig_name or one_id, index))
            if len(labeled_indexes) == 1:
                result = pdf_engine.answer_with_index(labeled_indexes[0][1], question, history=history_list)
                source_name = doc_ids[0]
            else:
                result = pdf_engine.answer_multi_doc(labeled_indexes, question, history=history_list)
                source_name = "multi.pdf"
        elif file is not None:
            _stored_in, in_path = _spool_upload(username, file)
            result = pdf_engine.answer_pdf_question(in_path, question, history=history_list, is_path=True)
            source_name = file.filename or "input.pdf"
        else:
            raise ValueError("Please upload a PDF or provide a previously indexed document.")

        transcript = (
            f"Question: {question}\n\nAnswer ({result['mode']}):\n{result['answer']}\n\nSources:\n"
            + "\n".join(f"- p.{s['page']} (score {s['score']}): {s['snippet']}" for s in result["sources"])
            + "\n"
        ).encode("utf-8")
        stored_out = unique_stored_name(username, source_name, "chat-pdf")
        # unique_stored_name keeps the source extension; force .txt for transcript
        if not stored_out.endswith(".txt"):
            stored_out = stored_out.rsplit(".", 1)[0] + ".txt"
        save_file(username, stored_out, transcript)
        _record_job(username, stored_out, stored_out, "chat-pdf")
        return {**result, "stored_name": stored_out}
    except HTTPException:
        raise
    except Exception as e:
        _log_error("chat-pdf", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/passport-photo")
def passport_photo(
    file: UploadFile = File(...),
    copies: int = Form(8),
    out_type: str = Form("sheet-pdf"),
    username: str = Depends(require_user),
):
    try:
        data = file.file.read()
        save_file(username, unique_stored_name(username, file.filename or "input.jpg", "input"), data)
        out, fname, mtype = pdf_engine.make_passport_photo(data, copies=copies, out_type=out_type)
        stored_out = unique_stored_name(username, fname, "passport-photo")
        save_file(username, stored_out, out)
        _record_job(username, fname, stored_out, "passport-photo")
        return _download_response(out, stored_out, mtype)
    except Exception as e:
        _log_error("passport-photo", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/remove-bg")
def remove_bg(file: UploadFile = File(...), username: str = Depends(require_user)):
    try:
        data = file.file.read()
        save_file(username, unique_stored_name(username, file.filename or "input.jpg", "input"), data)
        out, fname, mtype = pdf_engine.remove_background(data)
        stored_out = unique_stored_name(username, fname, "remove-bg")
        save_file(username, stored_out, out)
        _record_job(username, fname, stored_out, "remove-bg")
        return _download_response(out, stored_out, mtype)
    except Exception as e:
        _log_error("remove-bg", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/form-fields")
def form_fields(file: UploadFile = File(...), username: str = Depends(require_user)):
    """List AcroForm fields of a PDF: {fields: [{name, type, value, options}]}."""
    try:
        _stored_in, in_path = _spool_upload(username, file)
        return pdf_engine.get_pdf_form_fields(in_path)
    except Exception as e:
        _log_error("form-fields", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/fill-form")
def fill_form(
    file: UploadFile = File(...),
    values: str = Form("{}"),
    username: str = Depends(require_user),
):
    """Fill AcroForm fields from a JSON object string, e.g. {"name": "Rahim"}."""
    import json as _json

    try:
        try:
            parsed_values = _json.loads(values) if values else {}
        except Exception:
            raise ValueError('Form values must be valid JSON, e.g. {"name": "Rahim"}.')
        _stored_in, in_path = _spool_upload(username, file)
        out_name = os.path.splitext(file.filename or "filled.pdf")[0] + ".pdf"
        stored_out = unique_stored_name(username, out_name, "fill-form")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.fill_pdf_form(in_path, parsed_values, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, out_name, stored_out, "fill-form")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("fill-form", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


def _load_labeled_indexes(username: str, doc_ids):
    labeled = []
    for one_id in doc_ids:
        pdf_path, orig_name = _owned_stored_file(username, one_id)
        if not pdf_path:
            raise HTTPException(status_code=404, detail="Indexed document not found. Please upload the PDF again.")
        index_path = pdf_path + ".index.json"
        if os.path.isfile(index_path):
            index = pdf_engine.load_chat_index(index_path)
        else:
            index, _, _ = pdf_engine.build_chat_index_from_pdf(pdf_path, is_path=True)
            pdf_engine.save_chat_index(index_path, index)
            pdf_engine.cache_chat_index(index_path, index)
            sync_file(username, one_id + ".index.json")
        labeled.append((orig_name or one_id, index))
    return labeled


def _owned_chat_session(conn, session_id: int, username: str):
    return conn.execute(
        "SELECT * FROM chat_sessions WHERE id = ? AND username = ?", (session_id, username)
    ).fetchone()


def _append_chat_messages(session_id: int, question: str, result: dict) -> None:
    import json as _json

    conn = get_conn()
    try:
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content) VALUES (?, 'user', ?)",
            (session_id, question),
        )
        conn.execute(
            "INSERT INTO chat_messages (session_id, role, content, sources, mode) VALUES (?, 'assistant', ?, ?, ?)",
            (session_id, result["answer"], _json.dumps(result.get("sources", [])), result.get("mode", "")),
        )
        conn.execute("UPDATE chat_sessions SET updated_at = CURRENT_TIMESTAMP WHERE id = ?", (session_id,))
        # Auto-title from first question when title is empty.
        conn.execute(
            "UPDATE chat_sessions SET title = ? WHERE id = ? AND (title = '' OR title IS NULL)",
            (question[:60], session_id),
        )
        conn.commit()
    finally:
        conn.close()


@app.post("/api/chat/sessions")
def create_chat_session(
    doc_ids: str = Form(...), title: str = Form(""), username: str = Depends(require_user)
):
    import json as _json

    ids = [d.strip() for d in doc_ids.split(",") if d.strip()]
    if not ids:
        raise HTTPException(status_code=400, detail="Please upload at least one PDF first.")
    for one_id in ids:
        pdf_path, _ = _owned_stored_file(username, one_id)
        if not pdf_path:
            raise HTTPException(status_code=404, detail="Indexed document not found. Please upload the PDF again.")
    conn = get_conn()
    try:
        cur = conn.execute(
            "INSERT INTO chat_sessions (username, title, doc_ids) VALUES (?, ?, ?) RETURNING id",
            (username, title[:120], _json.dumps(ids)),
        )
        session_id = cur.fetchone()["id"]
        conn.commit()
    finally:
        conn.close()
    return {"session_id": session_id, "doc_ids": ids, "title": title}


@app.get("/api/chat/sessions")
def list_chat_sessions(username: str = Depends(require_user)):
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT s.id, s.title, s.doc_ids, s.created_at, s.updated_at, "
            "COUNT(m.id) AS message_count FROM chat_sessions s "
            "LEFT JOIN chat_messages m ON m.session_id = s.id "
            "WHERE s.username = ? GROUP BY s.id ORDER BY s.updated_at DESC",
            (username,),
        ).fetchall()
    finally:
        conn.close()
    import json as _json

    return {"sessions": [
        {"id": r["id"], "title": r["title"], "doc_ids": _json.loads(r["doc_ids"] or "[]"),
         "message_count": r["message_count"], "updated_at": r["updated_at"]}
        for r in rows
    ]}


@app.get("/api/chat/sessions/{session_id}")
def get_chat_session(session_id: int, username: str = Depends(require_user)):
    import json as _json

    conn = get_conn()
    try:
        session = _owned_chat_session(conn, session_id, username)
        if not session:
            raise HTTPException(status_code=404, detail="Chat session not found")
        msgs = conn.execute(
            "SELECT role, content, sources, mode, created_at FROM chat_messages "
            "WHERE session_id = ? ORDER BY id ASC",
            (session_id,),
        ).fetchall()
    finally:
        conn.close()
    return {
        "session_id": session["id"],
        "title": session["title"],
        "doc_ids": _json.loads(session["doc_ids"] or "[]"),
        "messages": [
            {"role": m["role"], "content": m["content"],
             "sources": _json.loads(m["sources"] or "[]"), "mode": m["mode"]}
            for m in msgs
        ],
    }


@app.delete("/api/chat/sessions/{session_id}")
def delete_chat_session(session_id: int, username: str = Depends(require_user)):
    conn = get_conn()
    try:
        session = _owned_chat_session(conn, session_id, username)
        if not session:
            raise HTTPException(status_code=404, detail="Chat session not found")
        conn.execute("DELETE FROM chat_messages WHERE session_id = ?", (session_id,))
        conn.execute("DELETE FROM chat_sessions WHERE id = ?", (session_id,))
        conn.commit()
    finally:
        conn.close()
    return {"status": "deleted", "session_id": session_id}


@app.post("/api/chat/sessions/{session_id}/messages")
def post_chat_session_message(
    session_id: int, question: str = Form(...), username: str = Depends(require_user)
):
    import json as _json

    conn = get_conn()
    try:
        session = _owned_chat_session(conn, session_id, username)
        if not session:
            raise HTTPException(status_code=404, detail="Chat session not found")
        doc_ids = _json.loads(session["doc_ids"] or "[]")
        hist_rows = conn.execute(
            "SELECT role, content FROM chat_messages WHERE session_id = ? ORDER BY id DESC LIMIT 6",
            (session_id,),
        ).fetchall()
    finally:
        conn.close()
    history_list = []
    pending_q = None
    for msg in reversed(hist_rows):
        if msg["role"] == "user":
            pending_q = msg["content"]
        elif pending_q is not None:
            history_list.append({"question": pending_q, "answer": msg["content"]})
            pending_q = None
    labeled = _load_labeled_indexes(username, doc_ids)
    try:
        if len(labeled) == 1:
            result = pdf_engine.answer_with_index(labeled[0][1], question, history=history_list)
        else:
            result = pdf_engine.answer_multi_doc(labeled, question, history=history_list)
    except Exception as e:
        _log_error("chat-session-message", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
    _append_chat_messages(session_id, question, result)
    return {**result, "session_id": session_id}


@app.post("/api/chat-pdf/stream")
def chat_pdf_stream(
    file: UploadFile = File(None),
    doc_id: str = Form(""),
    session_id: int = Form(0),
    question: str = Form(...),
    history: str = Form("[]"),
    username: str = Depends(require_user),
):
    """Streaming RAG (SSE): events sources -> mode -> token* -> done.

    With session_id, doc_ids/history come from the saved session and the
    Q&A pair is appended to it when the stream completes.
    """
    import json as _json

    try:
        history_list = []
        try:
            parsed = _json.loads(history) if history else []
            if isinstance(parsed, list):
                history_list = parsed
        except Exception:
            history_list = []

        labeled = None
        if session_id:
            conn = get_conn()
            try:
                session = _owned_chat_session(conn, session_id, username)
                if not session:
                    raise HTTPException(status_code=404, detail="Chat session not found")
                session_doc_ids = _json.loads(session["doc_ids"] or "[]")
                hist_rows = conn.execute(
                    "SELECT role, content FROM chat_messages WHERE session_id = ? ORDER BY id DESC LIMIT 6",
                    (session_id,),
                ).fetchall()
            finally:
                conn.close()
            db_history = []
            pending_q = None
            for msg in reversed(hist_rows):
                if msg["role"] == "user":
                    pending_q = msg["content"]
                elif pending_q is not None:
                    db_history.append({"question": pending_q, "answer": msg["content"]})
                    pending_q = None
            if db_history:
                history_list = db_history
            labeled = [(label, idx) for label, idx in _load_labeled_indexes(username, session_doc_ids)]
            # Keep doc labels only for multi-doc results.
            if len(labeled) == 1:
                labeled = [(None, labeled[0][1])]
            source_name = session_doc_ids[0] if session_doc_ids else "chat.pdf"
        elif doc_id:
            doc_ids = [d.strip() for d in doc_id.split(",") if d.strip()]
            loaded = _load_labeled_indexes(username, doc_ids)
            labeled = loaded if len(loaded) > 1 else [(None, loaded[0][1])]
            source_name = doc_ids[0]
        elif file is not None:
            _stored_in, in_path = _spool_upload(username, file)
            index, _, _ = pdf_engine.build_chat_index_from_pdf(in_path, is_path=True)
            labeled = [(None, index)]
            source_name = file.filename or "input.pdf"
        else:
            raise ValueError("Please upload a PDF or provide a previously indexed document.")

        hits = pdf_engine.prepare_hits(labeled, question, top_k=5)
    except HTTPException:
        raise
    except Exception as e:
        _log_error("chat-pdf-stream", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))

    sources = pdf_engine.sources_from_hits(hits)

    def _stream():
        full = ""
        mode = "offline (TF-IDF extractive)"
        yield f"data: { _json.dumps({'type': 'sources', 'sources': sources}, ensure_ascii=False) }\n\n"
        for ev in pdf_engine.stream_answer(question, hits, history=history_list):
            if ev["type"] == "mode":
                mode = ev["mode"]
            elif ev["type"] == "token":
                full += ev["text"]
            elif ev["type"] == "error":
                full += ev["text"]
            yield f"data: { _json.dumps(ev, ensure_ascii=False) }\n\n"
        result = {"answer": full, "sources": sources, "mode": mode}
        transcript = (
            f"Question: {question}\n\nAnswer ({mode}):\n{full}\n\nSources:\n"
            + "\n".join(f"- p.{s['page']} (score {s['score']}): {s['snippet']}" for s in sources)
            + "\n"
        ).encode("utf-8")
        stored_out = unique_stored_name(username, source_name, "chat-pdf")
        if not stored_out.endswith(".txt"):
            stored_out = stored_out.rsplit(".", 1)[0] + ".txt"
        save_file(username, stored_out, transcript)
        _record_job(username, stored_out, stored_out, "chat-pdf")
        if session_id:
            _append_chat_messages(session_id, question, result)
        yield f"data: { _json.dumps({'type': 'done', 'mode': mode, 'stored_name': stored_out, 'session_id': session_id}, ensure_ascii=False) }\n\n"

    return StreamingResponse(
        _stream(), media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/api/sign-cert")
def sign_cert(
    file: UploadFile = File(...),
    cert_file: UploadFile = File(...),
    cert_password: str = Form(...),
    reason: str = Form(""),
    location: str = Form(""),
    signer_name: str = Form(""),
    username: str = Depends(require_user),
):
    """Cryptographically sign a PDF with a PKCS#12 certificate (pyHanko).

    The certificate bytes are used in-memory only and are NOT stored.
    """
    try:
        _stored_in, in_path = _spool_upload(username, file)
        cert_data = cert_file.file.read()
        out_name = os.path.splitext(file.filename or "signed.pdf")[0] + "_signed.pdf"
        stored_out = unique_stored_name(username, out_name, "sign-cert")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.sign_pdf_cert(
            in_path, cert_data, cert_password,
            reason=reason, location=location, signer_name=signer_name, out_path=out_path,
        )
        sync_file(username, stored_out)
        _record_job(username, out_name, stored_out, "sign-cert")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("sign-cert", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/sign")
def sign(
    file: UploadFile = File(...),
    sig_data_url: str = Form(...),
    page_num: int = Form(1),
    pages: str = Form(""),
    x_pct: float = Form(70.0),
    y_pct: float = Form(80.0),
    width_pct: float = Form(20.0),
    username: str = Depends(require_user),
):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "signed.pdf", "sign")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.sign_pdf(
            in_path,
            sig_data_url=sig_data_url,
            page_num=page_num,
            pages=pages,
            x_pct=x_pct,
            y_pct=y_pct,
            width_pct=width_pct,
            out_path=out_path,
        )
        sync_file(username, stored_out)
        _record_job(username, file.filename or "signed.pdf", stored_out, "sign")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("sign", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/compare")
def compare(files: List[UploadFile] = File(...), username: str = Depends(require_user)):
    if len(files) != 2:
        raise HTTPException(status_code=400, detail="Please upload exactly 2 PDF files to compare.")
    try:
        _s1, p1 = _spool_upload(username, files[0])
        _s2, p2 = _spool_upload(username, files[1])
        stored_out = unique_stored_name(username, "comparison_report.html", "compare")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.compare_pdfs(p1, p2, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, "comparison_report.html", stored_out, "compare")
        return _file_download(out_path, stored_out, "text/html")
    except Exception as e:
        _log_error("compare", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.post("/api/redact")
def redact(file: UploadFile = File(...), terms: str = Form(...), username: str = Depends(require_user)):
    try:
        _stored_in, in_path = _spool_upload(username, file)
        stored_out = unique_stored_name(username, file.filename or "redacted.pdf", "redact")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.redact_pdf(in_path, terms=terms, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, file.filename or "redacted.pdf", stored_out, "redact")
        return _file_download(out_path, stored_out, "application/pdf")
    except Exception as e:
        _log_error("redact", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))


@app.get("/api/download/{stored_name}")
def download(stored_name: str, username: str = Depends(require_user)):
    conn = get_conn()
    try:
        job = conn.execute(
            "SELECT original_name FROM file_jobs WHERE username = ? AND stored_name = ?",
            (username, stored_name),
        ).fetchone()
    finally:
        conn.close()
    if not job:
        raise HTTPException(status_code=404, detail="File not found or not owned by you")
    fpath = ensure_local_copy(username, stored_name)
    if not fpath:
        raise HTTPException(status_code=404, detail="File missing from storage")
    media_types = {
        ".pdf": "application/pdf",
        ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
        ".xlsx": "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
        ".zip": "application/zip",
        ".txt": "text/plain",
        ".html": "text/html",
        ".jpg": "image/jpeg",
        ".jpeg": "image/jpeg",
        ".png": "image/png",
    }
    ext = os.path.splitext(stored_name)[1].lower()
    return _file_download(fpath, job["original_name"], media_types.get(ext, "application/octet-stream"))


@app.get("/api/files")
def list_files(username: str = Depends(require_user)):
    """List the current user's stored output files (newest first, unlimited)."""
    conn = get_conn()
    try:
        rows = conn.execute(
            "SELECT stored_name, original_name, action, created_at FROM file_jobs "
            "WHERE username = ? ORDER BY created_at DESC, id DESC",
            (username,),
        ).fetchall()
    finally:
        conn.close()
    files = []
    for r in rows:
        fpath = os.path.join(user_storage_path(username), r["stored_name"])
        files.append({
            "stored_name": r["stored_name"],
            "original_name": r["original_name"],
            "action": r["action"],
            "created_at": r["created_at"],
            "size_bytes": os.path.getsize(fpath) if os.path.isfile(fpath) else None,
        })
    return {"files": files}


@app.delete("/api/files/{stored_name}")
def delete_stored_file(stored_name: str, username: str = Depends(require_user)):
    conn = get_conn()
    try:
        row = conn.execute(
            "SELECT id FROM file_jobs WHERE username = ? AND stored_name = ?",
            (username, stored_name),
        ).fetchone()
        if not row:
            raise HTTPException(status_code=404, detail="File not found or not owned by you")
        conn.execute("DELETE FROM file_jobs WHERE id = ?", (row["id"],))
        conn.commit()
    finally:
        conn.close()
    delete_file(username, stored_name)
    return {"status": "deleted", "stored_name": stored_name}


@app.post("/api/batch")
def batch(
    files: List[UploadFile] = File(...),
    action: str = Form("compress"),
    param: str = Form(""),
    username: str = Depends(require_user),
):
    if not files:
        raise HTTPException(status_code=400, detail="Please upload at least 1 PDF file.")
    try:
        items = []
        for f in files:
            _stored_in, in_path = _spool_upload(username, f)
            items.append((f.filename or f"file_{len(items)}.pdf", in_path))
        stored_out = unique_stored_name(username, "batch_output.zip", "batch")
        out_path = os.path.join(user_storage_path(username), stored_out)
        pdf_engine.batch_process(items, action=action, param=param, out_path=out_path)
        sync_file(username, stored_out)
        _record_job(username, "batch_output.zip", stored_out, f"batch:{action}")
        return _file_download(out_path, stored_out, "application/zip")
    except Exception as e:
        _log_error("batch", e)
        raise HTTPException(status_code=400, detail=_error_detail(e))
