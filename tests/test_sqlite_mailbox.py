"""Unit tests for SqliteMailbox, MailStore, BaseIMAPMessage, and MimeSubPart."""

from __future__ import annotations

import email.message
import email.policy
import email.utils
import inspect
import tempfile
import time
import unittest
from pathlib import Path

from twisted.mail import imap4

from archive_of_our_inbox.backends import sqlite_mailbox
from archive_of_our_inbox.backends.sqlite_mailbox import MAIL_SCHEMA, MailStore, SqliteMailbox
from archive_of_our_inbox.imap.mime import BaseIMAPMessage, MimeSubPart, split_raw_body
from archive_of_our_inbox.poller import state as poller_state


class SqliteMailboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "mail.sqlite"

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_shared_mail_schema_not_duplicated(self) -> None:
        self.assertIn("CREATE TABLE IF NOT EXISTS messages", MAIL_SCHEMA)
        state_src = inspect.getsource(poller_state)
        self.assertNotIn("CREATE TABLE IF NOT EXISTS messages", state_src)
        self.assertIs(sqlite_mailbox.MAIL_SCHEMA, MAIL_SCHEMA)

    def test_uidvalidity_stable_and_duplicate_message_id_deduped(self) -> None:
        mbox = SqliteMailbox(self.db_path)
        uv1 = mbox.getUIDValidity()
        uid1 = mbox.addMessage(
            b"Subject: First\r\nMessage-ID: <dup@localhost>\r\n\r\nOne\r\n"
        ).result
        uid2 = mbox.addMessage(
            b"Subject: Duplicate\r\nMessage-ID: <dup@localhost>\r\n\r\nTwo\r\n"
        ).result
        self.assertEqual(uid1, uid2)
        self.assertEqual(mbox.getMessageCount(), 1)
        mbox.destroy()
        self.assertTrue(self.db_path.exists())

        reopened = SqliteMailbox(self.db_path)
        self.assertEqual(reopened.getUIDValidity(), uv1)
        self.assertEqual(reopened.getMessageCount(), 1)
        reopened.destroy()

    def test_store_case_insensitive_expunge_and_get_uid_bounds(self) -> None:
        mbox = SqliteMailbox(self.db_path)
        u1 = mbox.addMessage(b"Subject: 1\r\nMessage-ID: <1@localhost>\r\n\r\nA\r\n").result
        u2 = mbox.addMessage(b"Subject: 2\r\nMessage-ID: <2@localhost>\r\n\r\nB\r\n").result
        u3 = mbox.addMessage(b"Subject: 3\r\nMessage-ID: <3@localhost>\r\n\r\nC\r\n").result

        self.assertEqual(mbox.getUID(0), 0)
        self.assertEqual(mbox.getUID(99), 0)
        self.assertEqual(mbox.getUID(2), u2)

        res = mbox.store(imap4.MessageSet(u1), ["\\SEEN"], 1, uid=1)
        self.assertEqual(res, {1: ["\\Seen"]})
        self.assertEqual(mbox.getUnseenCount(), 2)

        mbox.store(imap4.MessageSet(u1), ["\\Deleted"], 1, uid=1)
        mbox.store(imap4.MessageSet(u3), ["\\DELETED"], 1, uid=1)
        expunged = mbox.expunge()
        self.assertEqual(expunged, [3, 1])
        self.assertEqual(mbox.getMessageCount(), 1)
        self.assertEqual(mbox.getUID(1), u2)
        mbox.destroy()

    def test_internal_date_round_trip_and_mime_subpart(self) -> None:
        msg = email.message.EmailMessage()
        msg["From"] = "sender@localhost"
        msg["To"] = "feeds@localhost"
        msg["Subject"] = "Multipart Test"
        msg.set_content("Plain body line\n")
        msg.add_alternative("<p>HTML body</p>\n", subtype="html")
        raw = msg.as_bytes(policy=email.policy.SMTP)

        epoch = 1700000000
        imap_msg = BaseIMAPMessage(uid=1, raw=raw, flags="S", internal_date=epoch)
        idate = imap_msg.getInternalDate()
        self.assertIsInstance(idate, str)
        parsed = email.utils.parsedate_tz(idate)
        self.assertIsNotNone(parsed)
        self.assertEqual(int(email.utils.mktime_tz(parsed)), epoch)  # type: ignore[arg-type]

        self.assertTrue(imap_msg.isMultipart())
        sub = imap_msg.getSubPart(0)
        self.assertIsInstance(sub, MimeSubPart)
        sub_body = sub.getBodyFile().read()
        self.assertEqual(sub.getSize(), len(sub_body))
        self.assertLess(sub.getSize(), imap_msg.getSize())

        lf_headers_crlf_body = b"Subject: Test\nFrom: a@localhost\n\nBody\r\n\r\nSecond\r\n"
        self.assertEqual(split_raw_body(lf_headers_crlf_body), b"Body\r\n\r\nSecond\r\n")

    def test_mailstore_prune_seen_only(self) -> None:
        store = MailStore(self.db_path)
        old_ts = time.time() - (45 * 86400)
        now_ts = time.time()
        store.db.execute(
            "INSERT INTO messages(message_id, raw, flags, internal_date) VALUES(?, ?, ?, ?)",
            ("<old-seen@localhost>", b"Subject: OldSeen\r\n\r\nx\r\n", "S", old_ts),
        )
        store.db.execute(
            "INSERT INTO messages(message_id, raw, flags, internal_date) VALUES(?, ?, ?, ?)",
            ("<old-unseen@localhost>", b"Subject: OldUnseen\r\n\r\nx\r\n", "", old_ts),
        )
        store.db.execute(
            "INSERT INTO messages(message_id, raw, flags, internal_date) VALUES(?, ?, ?, ?)",
            ("<new-seen@localhost>", b"Subject: NewSeen\r\n\r\nx\r\n", "S", now_ts),
        )
        store.db.commit()

        removed = store.prune_seen(30)
        self.assertEqual(removed, 1)
        self.assertEqual(store.count(), 2)
        self.assertEqual(store.unseen(), 1)
        store.close()

    def test_sqlite_mailbox_operational_logging(self) -> None:
        with self.assertLogs("archive_of_our_inbox.backends.sqlite_mailbox", level="INFO") as cm:
            mbox = SqliteMailbox(self.db_path)
            u1 = mbox.addMessage(b"Subject: A\r\nMessage-ID: <log1@localhost>\r\n\r\na\r\n").result
            mbox.addMessage(b"Subject: Dup\r\nMessage-ID: <log1@localhost>\r\n\r\nb\r\n")
            mbox.store(imap4.MessageSet(u1), ["\\Seen", "\\Deleted"], 1, uid=1)
            mbox.expunge()
            mbox.destroy()

        joined = "\n".join(cm.output)
        self.assertIn("SQLite append", joined)
        self.assertIn("duplicate message_id=", joined)
        self.assertIn("SQLite store", joined)
        self.assertIn("SQLite expunge", joined)


if __name__ == "__main__":
    unittest.main()
