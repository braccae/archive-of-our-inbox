"""SQLite-backed Twisted IMailbox and producer MailStore."""

from __future__ import annotations

import email.parser
import email.policy
import logging
import sqlite3
import time
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from twisted.internet import defer
from twisted.mail import imap4
from zope.interface import implementer

from archive_of_our_inbox.imap.flags import (
    MAILBOX_FLAGS,
    flags_to_letters,
    letters_to_imap,
    letters_to_str,
)
from archive_of_our_inbox.imap.mime import (
    BaseIMAPMessage,
    parse_imap_date,
    sanitize_header_value,
)

logger = logging.getLogger(__name__)

MAIL_SCHEMA = """
CREATE TABLE IF NOT EXISTS messages (
  uid           INTEGER PRIMARY KEY AUTOINCREMENT,
  message_id    TEXT UNIQUE,
  raw           BLOB NOT NULL,
  flags         TEXT NOT NULL DEFAULT '',
  internal_date REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS meta (
  key   TEXT PRIMARY KEY,
  value TEXT NOT NULL
);
"""


def connect_sqlite(path: Path, *, row_factory: Any = sqlite3.Row) -> sqlite3.Connection:
    """Open a SQLite connection configured with WAL mode and busy timeout."""
    db_path = Path(path)
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    if row_factory is not None:
        conn.row_factory = row_factory
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA busy_timeout=15000")
    return conn


def _read_raw_bytes(message: Any) -> bytes:
    if isinstance(message, (bytes, bytearray)):
        return bytes(message)
    if isinstance(message, str):
        return message.encode("utf-8")
    if hasattr(message, "seek"):
        message.seek(0)
    data = message.read()
    if isinstance(data, str):
        return data.encode("utf-8")
    return bytes(data)


def _extract_message_id(raw: bytes) -> str | None:
    headers = email.parser.BytesHeaderParser().parsebytes(raw)
    raw_id = headers.get("Message-ID")
    if not raw_id:
        return None
    cleaned = sanitize_header_value(str(raw_id))
    return cleaned if cleaned else None


@implementer(imap4.IMailbox, imap4.IMailboxInfo)
class SqliteMailbox:
    """Twisted ``IMailbox`` backed by ``mail.sqlite``."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db: sqlite3.Connection | None = connect_sqlite(self.db_path)
        self.listeners: list[Any] = []
        self.db.executescript(MAIL_SCHEMA)
        initial_uv = str((int(time.time()) & 0x7FFFFFFF) or 1)
        self.db.execute(
            "INSERT OR IGNORE INTO meta(key, value) VALUES('uidvalidity', ?)",
            (initial_uv,),
        )
        self.db.commit()
        logger.debug(
            "Opened SQLite mailbox %s (messages=%d unseen=%d uidvalidity=%d)",
            self.db_path,
            self.getMessageCount(),
            self.getUnseenCount(),
            self.getUIDValidity(),
        )

    def _conn(self) -> sqlite3.Connection:
        if self.db is None:
            raise RuntimeError("SqliteMailbox has been closed")
        return self.db

    def getFlags(self) -> list[str]:
        return list(MAILBOX_FLAGS)

    def getHierarchicalDelimiter(self) -> str:
        return "/"

    def getUIDValidity(self) -> int:
        row = self._conn().execute(
            "SELECT value FROM meta WHERE key = 'uidvalidity'"
        ).fetchone()
        return int(row["value"]) if row else 1

    def getUIDNext(self) -> int:
        conn = self._conn()
        max_row = conn.execute(
            "SELECT COALESCE(MAX(uid), 0) AS max_uid FROM messages"
        ).fetchone()
        max_uid = int(max_row["max_uid"]) if max_row else 0
        seq_val = 0
        try:
            seq_row = conn.execute(
                "SELECT seq FROM sqlite_sequence WHERE name = 'messages'"
            ).fetchone()
            if seq_row is not None:
                seq_val = int(seq_row["seq"])
        except sqlite3.OperationalError:
            seq_val = 0
        return max(seq_val, max_uid, 0) + 1

    def getUID(self, message: int) -> int:
        if message <= 0:
            return 0
        row = self._conn().execute(
            "SELECT uid FROM messages ORDER BY uid ASC LIMIT 1 OFFSET ?",
            (int(message) - 1,),
        ).fetchone()
        return int(row["uid"]) if row is not None else 0

    def getMessageCount(self) -> int:
        row = self._conn().execute("SELECT COUNT(*) AS cnt FROM messages").fetchone()
        return int(row["cnt"]) if row else 0

    def getRecentCount(self) -> int:
        return 0

    def getUnseenCount(self) -> int:
        row = self._conn().execute(
            "SELECT COUNT(*) AS cnt FROM messages WHERE instr(flags, 'S') = 0"
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def getFirstUnseen(self) -> int:
        row = self._conn().execute(
            """
            SELECT seq FROM (
                SELECT ROW_NUMBER() OVER (ORDER BY uid) AS seq, flags
                FROM messages
            )
            WHERE instr(flags, 'S') = 0
            ORDER BY seq ASC
            LIMIT 1
            """
        ).fetchone()
        return int(row["seq"]) if row is not None else 0

    def isWriteable(self) -> int:
        return 1

    def requestStatus(self, names: Iterable[bytes | str]) -> dict[bytes | str, int]:
        return imap4.statusRequestHelper(self, names)

    def addListener(self, listener: Any) -> None:
        if listener not in self.listeners:
            self.listeners.append(listener)

    def removeListener(self, listener: Any) -> None:
        if listener in self.listeners:
            self.listeners.remove(listener)

    def _selected(
        self, messages: imap4.MessageSet, uid: bool
    ) -> list[tuple[int, sqlite3.Row]]:
        conn = self._conn()
        summary = conn.execute(
            "SELECT COUNT(*) AS cnt, COALESCE(MAX(uid), 0) AS max_uid FROM messages"
        ).fetchone()
        count = int(summary["cnt"])
        if count == 0:
            return []
        max_uid = int(summary["max_uid"])
        last_val = max_uid if uid else count
        try:
            messages.last = last_val
        except ValueError:
            pass

        col = "uid" if uid else "seq"
        clauses: list[str] = []
        params: list[int] = []
        for low, high in messages.ranges:
            lo = last_val if low is None else int(low)
            hi = last_val if high is None else int(high)
            if lo > hi:
                lo, hi = hi, lo
            clauses.append(f"({col} BETWEEN ? AND ?)")
            params.extend((lo, hi))

        if not clauses:
            return []

        sql = (
            "SELECT seq, uid, raw, flags, internal_date "
            "FROM ("
            "  SELECT ROW_NUMBER() OVER (ORDER BY uid) AS seq, uid, raw, flags, internal_date "
            "  FROM messages"
            ") "
            f"WHERE {' OR '.join(clauses)} "
            "ORDER BY uid ASC"
        )
        rows = conn.execute(sql, params).fetchall()
        seen_uids: set[int] = set()
        selected: list[tuple[int, sqlite3.Row]] = []
        for row in rows:
            row_uid = int(row["uid"])
            if row_uid not in seen_uids:
                seen_uids.add(row_uid)
                selected.append((int(row["seq"]), row))
        return selected

    def getMessages(self, first: int, last: int | None = None) -> list[BaseIMAPMessage]:
        msg_set = imap4.MessageSet(first, last)
        return [msg for _, msg in self.fetch(msg_set, uid=0)]

    def fetch(
        self, messages: imap4.MessageSet, uid: int = 0
    ) -> list[tuple[int, BaseIMAPMessage]]:
        rows = self._selected(messages, bool(uid))
        return [
            (
                seq,
                BaseIMAPMessage(
                    uid=int(row["uid"]),
                    raw=bytes(row["raw"]),
                    flags=str(row["flags"]),
                    internal_date=float(row["internal_date"]),
                ),
            )
            for seq, row in rows
        ]

    def store(
        self,
        messages: imap4.MessageSet,
        flags: Iterable[str | bytes],
        mode: int,
        uid: int = 0,
    ) -> dict[int, list[str]]:
        conn = self._conn()
        target = flags_to_letters(flags)
        rows = self._selected(messages, bool(uid))
        updated: dict[int, list[str]] = {}
        dirty = False
        changed = 0
        for seq, row in rows:
            current = set(str(row["flags"]))
            if mode == 0:
                new_letters = set(target)
            elif mode > 0:
                new_letters = current | target
            else:
                new_letters = current - target
            new_str = letters_to_str(new_letters)
            if new_str != str(row["flags"]):
                conn.execute(
                    "UPDATE messages SET flags = ? WHERE uid = ?",
                    (new_str, int(row["uid"])),
                )
                dirty = True
                changed += 1
            updated[seq] = letters_to_imap(new_str)
        mode_str = "set" if mode == 0 else ("+add" if mode > 0 else "-remove")
        if dirty:
            conn.commit()
            logger.info(
                "SQLite store %s: updated %d message(s) (mode=%s flags=%s)",
                self.db_path.name,
                changed,
                mode_str,
                letters_to_imap(letters_to_str(target)),
            )
        else:
            logger.debug(
                "SQLite store %s: no changes (%d matched)",
                self.db_path.name,
                len(updated),
            )
        return updated

    def expunge(self) -> list[int]:
        conn = self._conn()
        rows = conn.execute(
            """
            SELECT seq, uid FROM (
                SELECT ROW_NUMBER() OVER (ORDER BY uid) AS seq, uid, flags
                FROM messages
            )
            WHERE instr(flags, 'T') > 0
            ORDER BY uid DESC
            """
        ).fetchall()
        if not rows:
            logger.debug("SQLite expunge %s: nothing to expunge", self.db_path.name)
            return []
        seqs = [int(row["seq"]) for row in rows]
        uids = [(int(row["uid"]),) for row in rows]
        conn.executemany("DELETE FROM messages WHERE uid = ?", uids)
        conn.commit()
        logger.info(
            "SQLite expunge %s: deleted %d message(s) (seqs=%s)",
            self.db_path.name,
            len(seqs),
            seqs,
        )
        return seqs

    def addMessage(
        self,
        message: Any,
        flags: Iterable[str | bytes] = (),
        date: Any = None,
    ) -> defer.Deferred[int]:
        conn = self._conn()
        raw = _read_raw_bytes(message)
        msg_id = _extract_message_id(raw)
        flag_str = letters_to_str(flags_to_letters(flags))
        internal_ts = parse_imap_date(date)

        cursor = conn.execute(
            "INSERT OR IGNORE INTO messages(message_id, raw, flags, internal_date) "
            "VALUES(?, ?, ?, ?)",
            (msg_id, raw, flag_str, internal_ts),
        )
        conn.commit()
        if cursor.rowcount > 0:
            uid = int(cursor.lastrowid)
            logger.info(
                "SQLite append %s: uid=%d message_id=%s flags=%s bytes=%d",
                self.db_path.name,
                uid,
                msg_id or "<none>",
                letters_to_imap(flag_str),
                len(raw),
            )
        else:
            existing = conn.execute(
                "SELECT uid FROM messages WHERE message_id = ?", (msg_id,)
            ).fetchone()
            if existing is None:
                raise RuntimeError("Failed to locate inserted or existing SQLite message row")
            uid = int(existing["uid"])
            logger.info(
                "SQLite append %s: duplicate message_id=%s ignored (existing uid=%d)",
                self.db_path.name,
                msg_id or "<none>",
                uid,
            )
        return defer.succeed(uid)

    def destroy(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None


class MailStore:
    """Poller-side writer for ``mail.sqlite`` sharing ``MAIL_SCHEMA``."""

    def __init__(self, db_path: Path) -> None:
        self.db_path = Path(db_path)
        self.db: sqlite3.Connection | None = connect_sqlite(self.db_path)
        self.db.executescript(MAIL_SCHEMA)
        self.db.commit()

    def _conn(self) -> sqlite3.Connection:
        if self.db is None:
            raise RuntimeError("MailStore has been closed")
        return self.db

    def add(self, msg: Any, entry: Any = None) -> bool:
        del entry
        raw = msg.as_bytes(policy=email.policy.SMTP)
        raw_id = msg.get("Message-ID")
        msg_id = sanitize_header_value(str(raw_id)) if raw_id else None
        if msg_id == "":
            msg_id = None
        conn = self._conn()
        cur = conn.execute(
            "INSERT OR IGNORE INTO messages(message_id, raw, flags, internal_date) "
            "VALUES(?, ?, '', ?)",
            (msg_id, raw, time.time()),
        )
        conn.commit()
        inserted = cur.rowcount > 0
        logger.debug(
            "MailStore add %s: %s message_id=%s bytes=%d",
            self.db_path.name,
            "inserted" if inserted else "duplicate",
            msg_id or "<none>",
            len(raw),
        )
        return inserted

    def prune_seen(self, retention_days: int) -> int:
        if retention_days <= 0:
            return 0
        cutoff = time.time() - (retention_days * 86400)
        conn = self._conn()
        cur = conn.execute(
            "DELETE FROM messages WHERE instr(flags, 'S') > 0 AND internal_date < ?",
            (cutoff,),
        )
        conn.commit()
        removed = int(cur.rowcount)
        logger.debug(
            "MailStore prune %s: removed %d seen message(s) older than %dd",
            self.db_path.name,
            removed,
            retention_days,
        )
        return removed

    def count(self) -> int:
        row = self._conn().execute("SELECT COUNT(*) AS cnt FROM messages").fetchone()
        return int(row["cnt"]) if row else 0

    def unseen(self) -> int:
        row = self._conn().execute(
            "SELECT COUNT(*) AS cnt FROM messages WHERE instr(flags, 'S') = 0"
        ).fetchone()
        return int(row["cnt"]) if row else 0

    def close(self) -> None:
        if self.db is not None:
            self.db.close()
            self.db = None
