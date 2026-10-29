"""The store: one SQLite file in WAL mode. Schema follows the design doc's data model.

Deviations from the doc, all additive:
- sessions gains title, pr, file_size, last_line and digested_turn (ingest and distill bookkeeping).
- jobs gains created_at and result.
- a small `meta` key/value table holds learned settings such as the ticket prefixes seen in branch names.
- vectors live in sqlite-vec tables keyed by rowid (notes_vec, chunks_vec), with *_vec_state tables recording
  what has been embedded; they exist only when sqlite-vec loads, and search falls back to FTS without them.
"""

import os
import secrets
import sqlite3
import threading
import time
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS projects (
  id TEXT PRIMARY KEY,
  name TEXT NOT NULL,
  root_path TEXT NOT NULL,
  remote_url TEXT,
  pack_rev INTEGER DEFAULT 0,
  updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sessions (
  id TEXT PRIMARY KEY,
  project_id TEXT REFERENCES projects(id),
  transcript_path TEXT NOT NULL,
  parent_session_id TEXT,
  entrypoint TEXT,
  cwd TEXT, worktree TEXT, branch TEXT,
  title TEXT, pr TEXT,
  started_at TEXT NOT NULL, ended_at TEXT,
  digest_note_id TEXT,
  last_offset INTEGER DEFAULT 0,
  last_line INTEGER DEFAULT 0,
  file_size INTEGER DEFAULT 0,
  digested_turn INTEGER
);
CREATE INDEX IF NOT EXISTS sessions_project ON sessions(project_id, started_at);

CREATE TABLE IF NOT EXISTS chunks (
  id INTEGER PRIMARY KEY,
  session_id TEXT REFERENCES sessions(id),
  turn_index INTEGER NOT NULL,
  role TEXT NOT NULL,
  ts TEXT NOT NULL,
  line_start INTEGER, line_end INTEGER,
  text TEXT NOT NULL,
  tools_used TEXT,
  files_touched TEXT
);
CREATE INDEX IF NOT EXISTS chunks_session ON chunks(session_id, turn_index);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_fts USING fts5(text, content='chunks', content_rowid='id', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS chunks_ai AFTER INSERT ON chunks BEGIN
  INSERT INTO chunks_fts(rowid, text) VALUES (new.id, new.text);
END;
CREATE TRIGGER IF NOT EXISTS chunks_ad AFTER DELETE ON chunks BEGIN
  INSERT INTO chunks_fts(chunks_fts, rowid, text) VALUES ('delete', old.id, old.text);
END;

CREATE TABLE IF NOT EXISTS notes (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL,
  scope TEXT NOT NULL,
  project_id TEXT,
  title TEXT NOT NULL,
  body TEXT NOT NULL,
  tags TEXT,
  confidence REAL NOT NULL,
  status TEXT NOT NULL,
  supersedes TEXT REFERENCES notes(id),
  superseded_by TEXT REFERENCES notes(id),
  source_session_id TEXT, source_chunk_ids TEXT,
  created_at TEXT NOT NULL, valid_from TEXT, last_seen_at TEXT,
  mirrored_to TEXT
);
CREATE INDEX IF NOT EXISTS notes_kind ON notes(status, kind, project_id);
CREATE VIRTUAL TABLE IF NOT EXISTS notes_fts USING fts5(title, body, tags, content='notes', content_rowid='rowid', tokenize='porter unicode61');
CREATE TRIGGER IF NOT EXISTS notes_ai AFTER INSERT ON notes BEGIN
  INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.rowid, new.title, new.body, new.tags);
END;
CREATE TRIGGER IF NOT EXISTS notes_ad AFTER DELETE ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES ('delete', old.rowid, old.title, old.body, old.tags);
END;
CREATE TRIGGER IF NOT EXISTS notes_au AFTER UPDATE OF title, body, tags ON notes BEGIN
  INSERT INTO notes_fts(notes_fts, rowid, title, body, tags) VALUES ('delete', old.rowid, old.title, old.body, old.tags);
  INSERT INTO notes_fts(rowid, title, body, tags) VALUES (new.rowid, new.title, new.body, new.tags);
END;

CREATE TABLE IF NOT EXISTS entities (
  id TEXT PRIMARY KEY,
  kind TEXT NOT NULL, name TEXT NOT NULL, meta TEXT
);
CREATE TABLE IF NOT EXISTS note_entities (note_id TEXT, entity_id TEXT, PRIMARY KEY (note_id, entity_id));

CREATE TABLE IF NOT EXISTS board (
  session_id TEXT PRIMARY KEY REFERENCES sessions(id),
  project_id TEXT NOT NULL,
  worktree TEXT, branch TEXT, ticket TEXT, pr TEXT,
  task TEXT,
  files TEXT,
  heartbeat_at TEXT NOT NULL,
  released_at TEXT
);

CREATE TABLE IF NOT EXISTS review_queue (
  id TEXT PRIMARY KEY,
  proposed_note_id TEXT REFERENCES notes(id),
  action TEXT NOT NULL,
  problem TEXT, cause TEXT, fix TEXT, where_ TEXT,
  created_at TEXT NOT NULL, decided_at TEXT, decision TEXT
);

CREATE TABLE IF NOT EXISTS jobs (
  id TEXT PRIMARY KEY, kind TEXT NOT NULL,
  target TEXT, status TEXT NOT NULL, started_at TEXT, finished_at TEXT, error TEXT,
  created_at TEXT, result TEXT
);

CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL);

CREATE TABLE IF NOT EXISTS prs (
  url TEXT PRIMARY KEY, repo TEXT NOT NULL, number INTEGER NOT NULL,
  title TEXT, head TEXT, state TEXT, merged_at TEXT,
  first_seen TEXT, last_checked TEXT, debriefed_at TEXT, debrief_note_id TEXT
);

CREATE TABLE IF NOT EXISTS consolidation (
  id INTEGER PRIMARY KEY,
  a_id TEXT NOT NULL, b_id TEXT NOT NULL, similarity REAL,
  created_at TEXT NOT NULL, decided_at TEXT, verdict TEXT,
  UNIQUE(a_id, b_id)
);

CREATE TABLE IF NOT EXISTS dispatches (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL, request TEXT NOT NULL, item_id TEXT, action TEXT NOT NULL, title TEXT
);

CREATE TABLE IF NOT EXISTS recall_log (
  id INTEGER PRIMARY KEY,
  ts TEXT NOT NULL, session_id TEXT, project_id TEXT,
  prompt TEXT, note_ids TEXT, similarities TEXT,
  mode TEXT, injected INTEGER DEFAULT 0
);
"""


def iso(dt: datetime) -> str:
    """The one timestamp format in the store (UTC, milliseconds, Z), so text comparison is time comparison."""
    return dt.astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def now_iso() -> str:
    return iso(datetime.now(timezone.utc))


def ago(**delta) -> str:
    """now - timedelta(**delta), in the store's format: for cutoffs."""
    from datetime import timedelta

    return iso(datetime.now(timezone.utc) - timedelta(**delta))


def parse_iso(ts: str | None) -> datetime | None:
    if not ts:
        return None
    try:
        return datetime.fromisoformat(ts.replace("Z", "+00:00"))
    except ValueError:
        return None


_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"


def ulid() -> str:
    """26-char ULID: 48-bit ms timestamp + 80 random bits, Crockford base32."""
    value = (int(time.time() * 1000) << 80) | secrets.randbits(80)
    out = []
    for _ in range(26):
        out.append(_CROCKFORD[value & 31])
        value >>= 5
    return "".join(reversed(out))


def _load_vec(conn: sqlite3.Connection) -> bool:
    try:
        import sqlite_vec

        conn.enable_load_extension(True)
        sqlite_vec.load(conn)
        conn.enable_load_extension(False)
        return True
    except Exception:
        return False


# Whether sqlite-vec loads in this process; vector tables and vector search exist only when it does.
VEC_AVAILABLE = _load_vec(sqlite3.connect(":memory:"))

VEC_SCHEMA = """
CREATE VIRTUAL TABLE IF NOT EXISTS notes_vec USING vec0(embedding float[384] distance_metric=cosine);
CREATE TABLE IF NOT EXISTS notes_vec_state (rid INTEGER PRIMARY KEY, sha TEXT NOT NULL);
CREATE VIRTUAL TABLE IF NOT EXISTS chunks_vec USING vec0(embedding float[384] distance_metric=cosine);
CREATE TABLE IF NOT EXISTS chunks_vec_state (id INTEGER PRIMARY KEY);
"""


def connect(path: Path) -> sqlite3.Connection:
    path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=10, check_same_thread=False, isolation_level=None)
    if VEC_AVAILABLE:
        _load_vec(conn)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=10000")
    conn.execute("PRAGMA foreign_keys=OFF")
    return conn


# Columns added after a store may already exist; init() adds whichever are missing.
MIGRATIONS = {
    "sessions": {"digested_turn": "INTEGER"},
    "jobs": {"created_at": "TEXT", "result": "TEXT"},
}


def init(conn: sqlite3.Connection) -> None:
    conn.executescript(SCHEMA)
    for table, cols in MIGRATIONS.items():
        have = {r["name"] for r in conn.execute(f"PRAGMA table_info({table})")}
        for col, decl in cols.items():
            if col not in have:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {col} {decl}")
    conn.execute("CREATE INDEX IF NOT EXISTS jobs_status ON jobs(status, created_at)")
    if VEC_AVAILABLE:
        conn.executescript(VEC_SCHEMA)
    try:
        os.chmod(conn.execute("PRAGMA database_list").fetchone()["file"], 0o600)
    except (OSError, TypeError):
        pass


def get_meta(conn: sqlite3.Connection, key: str, default: str | None = None) -> str | None:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return row["value"] if row else default


def set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        (key, value),
    )


class Store:
    """Thread-local connections over one file, plus a process-wide write lock.

    WAL lets readers run alongside the writer; the lock keeps this process's writers
    (hook handlers, MCP tools, the ingester thread) from contending on BEGIN IMMEDIATE.
    """

    def __init__(self, path: Path):
        self.path = path
        self._local = threading.local()
        self.write_lock = threading.RLock()
        init(self.conn())

    def conn(self) -> sqlite3.Connection:
        conn = getattr(self._local, "conn", None)
        if conn is None:
            conn = connect(self.path)
            self._local.conn = conn
        return conn

    def write(self):
        return _WriteTxn(self)


class _WriteTxn:
    def __init__(self, store: Store):
        self.store = store

    def __enter__(self) -> sqlite3.Connection:
        self.store.write_lock.acquire()
        self.conn = self.store.conn()
        self.conn.execute("BEGIN IMMEDIATE")
        return self.conn

    def __exit__(self, exc_type, exc, tb):
        try:
            self.conn.execute("ROLLBACK" if exc_type else "COMMIT")
        finally:
            self.store.write_lock.release()
        return False
