"""SQLite persistence: sources, documents, events, benchmark batches."""
from __future__ import annotations

import json
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any

from .models import SourceItem

SCHEMA = """
CREATE TABLE IF NOT EXISTS settings (key TEXT PRIMARY KEY, value TEXT NOT NULL);
CREATE TABLE IF NOT EXISTS sources (
  id INTEGER PRIMARY KEY, kind TEXT NOT NULL, name TEXT NOT NULL UNIQUE,
  enabled INTEGER NOT NULL DEFAULT 1, config TEXT NOT NULL DEFAULT '{}'
);
CREATE TABLE IF NOT EXISTS documents (
  id INTEGER PRIMARY KEY, source_id INTEGER NOT NULL, key TEXT NOT NULL,
  title TEXT, location TEXT, doc_type TEXT, size INTEGER DEFAULT 0, version TEXT,
  client TEXT, modified REAL, url TEXT, payload TEXT,
  status TEXT NOT NULL DEFAULT 'pending', error TEXT, engine TEXT, chars INTEGER,
  duration_s REAL, out_relpath TEXT, remote_id TEXT, updated_at REAL,
  UNIQUE(source_id, key)
);
CREATE INDEX IF NOT EXISTS documents_status ON documents(status);
CREATE TABLE IF NOT EXISTS events (
  id INTEGER PRIMARY KEY, ts REAL NOT NULL, level TEXT NOT NULL, message TEXT NOT NULL,
  document_id INTEGER
);
CREATE TABLE IF NOT EXISTS batches (
  id INTEGER PRIMARY KEY, started_at REAL, ended_at REAL, files INTEGER, bytes INTEGER,
  errors INTEGER, peak_rss_mb INTEGER
);
"""

STATUSES = ("pending", "done", "error", "skipped", "empty", "deleted")


def _open(path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(path, timeout=60)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout=60000")
    conn.execute("PRAGMA synchronous=NORMAL")
    return conn


class ThreadConnection:
    """One SQLite connection per thread behind a single object.

    The web server (several worker threads) and the indexing thread used to share one connection:
    concurrent use corrupted its transaction state ("bad parameter or other API misuse") and every
    later request failed until restart. Each thread now gets its own connection (WAL allows
    concurrent readers with one writer)."""

    def __init__(self, path: Path):
        self.path = Path(path)
        self._local = threading.local()

    def _conn(self) -> sqlite3.Connection:
        c = getattr(self._local, "conn", None)
        if c is None:
            c = self._local.conn = _open(self.path)
        return c

    def __getattr__(self, name):
        return getattr(self._conn(), name)

    def execute(self, *a, **k):
        return self._conn().execute(*a, **k)

    def executemany(self, *a, **k):
        return self._conn().executemany(*a, **k)

    def executescript(self, *a, **k):
        return self._conn().executescript(*a, **k)

    def commit(self):
        return self._conn().commit()

    def rollback(self):
        return self._conn().rollback()

    def close(self):
        c = getattr(self._local, "conn", None)
        if c is not None:
            c.close()
            self._local.conn = None


def connect(path: Path) -> ThreadConnection:
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    first = _open(path)
    first.execute("PRAGMA journal_mode=WAL")
    first.executescript(SCHEMA)
    first.close()
    return ThreadConnection(path)


def log_event(conn: sqlite3.Connection, level: str, message: str, document_id: int | None = None) -> None:
    conn.execute(
        "INSERT INTO events(ts, level, message, document_id) VALUES(?,?,?,?)",
        (time.time(), level, message, document_id),
    )
    # keep the journal bounded
    conn.execute("DELETE FROM events WHERE id <= (SELECT MAX(id) FROM events) - 20000")
    conn.commit()


def list_events(conn: sqlite3.Connection, level: str | None = None, limit: int = 200) -> list[dict]:
    q, args = "SELECT * FROM events", []
    if level:
        q += " WHERE level=?"
        args.append(level)
    q += " ORDER BY id DESC LIMIT ?"
    args.append(limit)
    return [dict(r) for r in conn.execute(q, args)]


def upsert_document(conn: sqlite3.Connection, item: SourceItem) -> tuple[int, bool]:
    """Insert or refresh a document. Returns (id, changed); changed docs go back to pending."""
    row = conn.execute(
        "SELECT id, version, status FROM documents WHERE source_id=? AND key=?",
        (item.source_id, item.key),
    ).fetchone()
    meta = (item.title, item.location, item.doc_type, item.size, item.client,
            item.modified.timestamp() if item.modified else None, item.url, item.inline_html)
    now = time.time()
    if row is None:
        cur = conn.execute(
            "INSERT INTO documents(source_id, key, title, location, doc_type, size, client, modified, url,"
            " payload, version, status, updated_at) VALUES(?,?,?,?,?,?,?,?,?,?,?,'pending',?)",
            (item.source_id, item.key, *meta, item.version, now),
        )
        conn.commit()
        return cur.lastrowid, True
    changed = row["version"] != item.version or row["status"] == "deleted"
    if changed:
        conn.execute(
            "UPDATE documents SET title=?, location=?, doc_type=?, size=?, client=?, modified=?, url=?,"
            " payload=?, version=?, status='pending', error=NULL, updated_at=? WHERE id=?",
            (*meta, item.version, now, row["id"]),
        )
    else:
        conn.execute(
            "UPDATE documents SET title=?, location=?, doc_type=?, size=?, client=?, modified=?, url=?,"
            " payload=? WHERE id=?",
            (*meta, row["id"]),
        )
    conn.commit()
    return row["id"], changed


def set_status(conn: sqlite3.Connection, doc_id: int, status: str, **fields: Any) -> None:
    assert status in STATUSES, status
    cols = {"status": status, "updated_at": time.time(), **fields}
    sets = ", ".join(f"{k}=?" for k in cols)
    conn.execute(f"UPDATE documents SET {sets} WHERE id=?", (*cols.values(), doc_id))
    conn.commit()


def get_document(conn: sqlite3.Connection, doc_id: int) -> dict | None:
    row = conn.execute("SELECT * FROM documents WHERE id=?", (doc_id,)).fetchone()
    return dict(row) if row else None


def status_counts(conn: sqlite3.Connection) -> dict[str, int]:
    counts = {s: 0 for s in STATUSES}
    for r in conn.execute("SELECT status, COUNT(*) n FROM documents GROUP BY status"):
        counts[r["status"]] = r["n"]
    return counts


def pending_bytes(conn: sqlite3.Connection) -> int:
    return conn.execute("SELECT COALESCE(SUM(size),0) FROM documents WHERE status='pending'").fetchone()[0]


def _source_row(r: sqlite3.Row) -> dict:
    d = dict(r)
    d["enabled"] = bool(d["enabled"])
    d["config"] = json.loads(d["config"])
    return d


def list_sources(conn: sqlite3.Connection, kind: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM sources", []
    if kind:
        q += " WHERE kind=?"
        args.append(kind)
    return [_source_row(r) for r in conn.execute(q + " ORDER BY name", args)]


def get_source(conn: sqlite3.Connection, source_id: int) -> dict | None:
    r = conn.execute("SELECT * FROM sources WHERE id=?", (source_id,)).fetchone()
    return _source_row(r) if r else None


def save_source(conn: sqlite3.Connection, kind: str, name: str, enabled: bool, config: dict,
                source_id: int | None = None) -> int:
    if source_id is None:
        cur = conn.execute("INSERT INTO sources(kind, name, enabled, config) VALUES(?,?,?,?)",
                           (kind, name, int(enabled), json.dumps(config)))
        conn.commit()
        return cur.lastrowid
    conn.execute("UPDATE sources SET kind=?, name=?, enabled=?, config=? WHERE id=?",
                 (kind, name, int(enabled), json.dumps(config), source_id))
    conn.commit()
    return source_id


def delete_source(conn: sqlite3.Connection, source_id: int) -> None:
    conn.execute("DELETE FROM sources WHERE id=?", (source_id,))
    conn.commit()
