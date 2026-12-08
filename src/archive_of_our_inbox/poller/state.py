"""SQLite feed poll state and work deduplication database."""

from __future__ import annotations

import datetime
import hashlib
import sqlite3
from pathlib import Path
from typing import Any

from archive_of_our_inbox.backends.sqlite_mailbox import connect_sqlite
from archive_of_our_inbox.poller.atom import Entry

STATE_SCHEMA = """
CREATE TABLE IF NOT EXISTS feeds (
  feed_id      TEXT PRIMARY KEY,
  url          TEXT NOT NULL,
  name         TEXT,
  last_poll_at TEXT,
  last_ok_at   TEXT,
  last_error   TEXT
);
CREATE TABLE IF NOT EXISTS works (
  work_id      TEXT PRIMARY KEY,
  url          TEXT NOT NULL,
  title        TEXT,
  feed_id      TEXT NOT NULL,
  feed_updated TEXT,
  sent_at      TEXT
);
"""


def feed_id(url: str) -> str:
    """Return stable 16-hex-char identifier derived from feed URL."""
    return hashlib.sha256(url.encode("utf-8")).hexdigest()[:16]


def _utc_now_iso() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_iso(ts: str) -> datetime.datetime | None:
    cleaned = ts.strip()
    if not cleaned:
        return None
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=datetime.timezone.utc)
    return dt


class State:
    """SQLite state tracker for feed health and sent work deduplication."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db: sqlite3.Connection | None = connect_sqlite(self.db_path)
        self.db.executescript(STATE_SCHEMA)
        self.db.commit()

    def _conn(self) -> sqlite3.Connection:
        if self.db is None:
            raise RuntimeError("State DB has been closed")
        return self.db

    def is_known_feed(self, fid: str) -> bool:
        row = self._conn().execute(
            "SELECT last_ok_at FROM feeds WHERE feed_id = ?", (fid,)
        ).fetchone()
        return row is not None and bool(row["last_ok_at"])

    def should_send(
        self, entry: Entry, fid: str, *, resend_on_update: bool = False
    ) -> bool:
        del fid
        row = self._conn().execute(
            "SELECT feed_updated FROM works WHERE work_id = ?", (entry.work_id,)
        ).fetchone()
        if row is None:
            return True
        if not resend_on_update:
            return False

        stored_raw = str(row["feed_updated"] or "")
        if not entry.updated:
            return False
        if not stored_raw:
            return True

        new_dt = _parse_iso(entry.updated)
        old_dt = _parse_iso(stored_raw)
        if new_dt is not None and old_dt is not None:
            return new_dt > old_dt
        return entry.updated > stored_raw

    def mark_sent(self, entry: Entry, fid: str) -> None:
        conn = self._conn()
        conn.execute(
            """
            INSERT INTO works(work_id, url, title, feed_id, feed_updated, sent_at)
            VALUES(?, ?, ?, ?, ?, ?)
            ON CONFLICT(work_id) DO UPDATE SET
                url = excluded.url,
                title = excluded.title,
                feed_id = excluded.feed_id,
                feed_updated = excluded.feed_updated,
                sent_at = excluded.sent_at
            """,
            (entry.work_id, entry.url, entry.title, fid, entry.updated, _utc_now_iso()),
        )
        conn.commit()

    def record_ok(self, fid: str, url: str, name: str) -> None:
        now = _utc_now_iso()
        conn = self._conn()
        conn.execute(
            """
            INSERT INTO feeds(feed_id, url, name, last_poll_at, last_ok_at, last_error)
            VALUES(?, ?, ?, ?, ?, NULL)
            ON CONFLICT(feed_id) DO UPDATE SET
                url = excluded.url,
                name = excluded.name,
                last_poll_at = excluded.last_poll_at,
                last_ok_at = excluded.last_ok_at,
                last_error = NULL
            """,
            (fid, url, name, now, now),
        )
        conn.commit()

    def record_error(self, fid: str, url: str, name: str, err: str) -> None:
        now = _utc_now_iso()
        conn = self._conn()
        conn.execute(
            """
            INSERT INTO feeds(feed_id, url, name, last_poll_at, last_ok_at, last_error)
            VALUES(?, ?, ?, ?, NULL, ?)
            ON CONFLICT(feed_id) DO UPDATE SET
                url = excluded.url,
                name = excluded.name,
                last_poll_at = excluded.last_poll_at,
                last_error = excluded.last_error
            """,
            (fid, url, name, now, err),
        )
        conn.commit()

    def status(self) -> list[dict[str, Any]]:
        rows = self._conn().execute(
            "SELECT feed_id, url, name, last_poll_at, last_ok_at, last_error "
            "FROM feeds ORDER BY name ASC, feed_id ASC"
        ).fetchall()
        return [dict(row) for row in rows]

    def works_count(self) -> int:
        row = self._conn().execute("SELECT COUNT(*) AS cnt FROM works").fetchone()
        return int(row["cnt"]) if row else 0

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None
