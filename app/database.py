import os
import sqlite3

BASE_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _load_dotenv() -> None:
    """Load KEY=VAL lines from <project>/.env into os.environ (setdefault).

    Real environment variables take precedence. .env is gitignored and
    must never be committed (it may contain DATABASE_URL secrets).
    """
    env_path = os.path.join(BASE_DIR, ".env")
    if not os.path.isfile(env_path):
        return
    try:
        with open(env_path, encoding="utf-8") as f:
            lines = f.read().splitlines()
    except OSError:
        return
    for line in lines:
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, _, val = line.partition("=")
        os.environ.setdefault(key.strip(), val.strip().strip('"').strip("'"))


_load_dotenv()

DB_PATH = os.environ.get("PDFM_DB_PATH") or os.path.join(BASE_DIR, "pdfmanip.db")
STORAGE_ROOT = os.environ.get("PDFM_STORAGE_ROOT") or os.path.join(BASE_DIR, "storage")
os.makedirs(STORAGE_ROOT, exist_ok=True)

# Set DATABASE_URL (postgresql://...) to use Postgres (Neon/Supabase/local PG);
# otherwise fall back to local SQLite. All application SQL uses ? placeholders
# and named-column row access, which the Postgres wrapper translates.
DATABASE_URL = os.environ.get("DATABASE_URL", "")


def _is_postgres_url(url: str) -> bool:
    return url.startswith("postgres://") or url.startswith("postgresql://")


class _PgCursor:
    """Minimal cursor facade over a psycopg cursor (dict rows)."""

    def __init__(self, cur):
        self._cur = cur

    def fetchone(self):
        return self._cur.fetchone()

    def fetchall(self):
        return self._cur.fetchall()

    def __iter__(self):
        # sqlite3 cursors are directly iterable; mirror that so set/list
        # comprehensions over SELECT results work on Postgres too.
        return iter(self._cur)

    @property
    def lastrowid(self):
        # psycopg has no lastrowid; INSERTs that need the id use RETURNING.
        return None


class _PgConn:
    """Translate sqlite-style ? placeholders to psycopg %s; dict rows."""

    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        from psycopg.rows import dict_row

        cur = self._conn.cursor(row_factory=dict_row)
        cur.execute(sql.replace("?", "%s"), params or ())
        return _PgCursor(cur)

    def executescript(self, script: str):
        self._conn.execute(script)

    def commit(self):
        self._conn.commit()

    def close(self):
        self._conn.close()


def get_conn():
    if _is_postgres_url(DATABASE_URL):
        import psycopg

        # prepare_threshold=None keeps compatibility with transaction-mode
        # poolers (Neon/Supabase PgBouncer) that reject prepared statements.
        conn = psycopg.connect(DATABASE_URL, prepare_threshold=None, connect_timeout=30)
        return _PgConn(conn)
    conn = sqlite3.connect(DB_PATH, timeout=30)
    conn.row_factory = sqlite3.Row
    return conn


_SQLITE_DDL = """
    CREATE TABLE IF NOT EXISTS users (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS file_jobs (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        owner_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        original_name TEXT NOT NULL,
        stored_name TEXT UNIQUE NOT NULL,
        file_path TEXT NOT NULL,
        action TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS chat_sessions (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        username TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        doc_ids TEXT NOT NULL DEFAULT '[]',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP,
        updated_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS chat_messages (
        id INTEGER PRIMARY KEY AUTOINCREMENT,
        session_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        sources TEXT NOT NULL DEFAULT '[]',
        mode TEXT NOT NULL DEFAULT '',
        created_at TEXT DEFAULT CURRENT_TIMESTAMP
    );
    """

_PG_DDL = """
    CREATE TABLE IF NOT EXISTS users (
        id BIGSERIAL PRIMARY KEY,
        username TEXT UNIQUE NOT NULL,
        password_hash TEXT NOT NULL,
        is_admin INTEGER NOT NULL DEFAULT 0,
        disabled INTEGER NOT NULL DEFAULT 0,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS file_jobs (
        id BIGSERIAL PRIMARY KEY,
        owner_id INTEGER NOT NULL,
        username TEXT NOT NULL,
        original_name TEXT NOT NULL,
        stored_name TEXT UNIQUE NOT NULL,
        file_path TEXT NOT NULL,
        action TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS sessions (
        token_hash TEXT PRIMARY KEY,
        username TEXT NOT NULL,
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        expires_at TEXT NOT NULL
    );
    CREATE TABLE IF NOT EXISTS chat_sessions (
        id BIGSERIAL PRIMARY KEY,
        username TEXT NOT NULL,
        title TEXT NOT NULL DEFAULT '',
        doc_ids TEXT NOT NULL DEFAULT '[]',
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP,
        updated_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    );
    CREATE TABLE IF NOT EXISTS chat_messages (
        id BIGSERIAL PRIMARY KEY,
        session_id INTEGER NOT NULL,
        role TEXT NOT NULL,
        content TEXT NOT NULL,
        sources TEXT NOT NULL DEFAULT '[]',
        mode TEXT NOT NULL DEFAULT '',
        created_at TIMESTAMPTZ DEFAULT CURRENT_TIMESTAMP
    );
    """


def init_db():
    conn = get_conn()
    try:
        if _is_postgres_url(DATABASE_URL):
            conn.executescript(_PG_DDL)
            conn.commit()
            return
        conn.execute("PRAGMA journal_mode=WAL")
        conn.executescript(_SQLITE_DDL)
        cols = [r["name"] for r in conn.execute("PRAGMA table_info(users)")]
        if "is_admin" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN is_admin INTEGER NOT NULL DEFAULT 0")
        if "disabled" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN disabled INTEGER NOT NULL DEFAULT 0")
        conn.commit()
    finally:
        conn.close()
