"""Unit tests for MaildirMailbox UID mapping, flags, expunge, mtime, and pruning."""

from __future__ import annotations

import email.utils
import io
import json
import os
import tempfile
import time
import unittest
from pathlib import Path

from twisted.mail import imap4

from archive_of_our_inbox.backends.maildir_mailbox import MaildirMailbox


class MaildirMailboxTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.repo_root = Path(self.tmp.name)
        self.maildir_path = self.repo_root / "Maildir"
        self.uidmap_path = self.repo_root / ".uidmap.json"
        for sub in ("cur", "new", "tmp"):
            (self.maildir_path / sub).mkdir(parents=True, exist_ok=True)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_sorted_uid_assignment_persistence_and_delete(self) -> None:
        (self.maildir_path / "new" / "z_second").write_bytes(
            b"Subject: Z\r\n\r\nBody Z\r\n"
        )
        (self.maildir_path / "new" / "a_first").write_bytes(
            b"Subject: A\r\n\r\nBody A\r\n"
        )

        mbox = MaildirMailbox(self.maildir_path, uidmap_path=self.uidmap_path)
        self.assertTrue(self.uidmap_path.exists())
        data = json.loads(self.uidmap_path.read_text(encoding="utf-8"))
        self.assertEqual(data["uids"], {"a_first": 1, "z_second": 2})
        self.assertEqual(data["next_uid"], 3)
        uv = mbox.getUIDValidity()
        mbox.destroy()

        # Delete a_first from disk and reload; z_second must keep UID 2 and next_uid=3.
        (self.maildir_path / "new" / "a_first").unlink()
        reloaded = MaildirMailbox(self.maildir_path, uidmap_path=self.uidmap_path)
        self.assertEqual(reloaded.getUIDValidity(), uv)
        self.assertEqual(reloaded.getMessageCount(), 1)
        self.assertEqual(reloaded.getUID(1), 2)
        self.assertEqual(reloaded.getUIDNext(), 3)
        reloaded.destroy()

    def test_cur_precedence_and_refresh_never_mutates(self) -> None:
        (self.maildir_path / "new" / "dup_base").write_bytes(b"Subject: New\r\n\r\nNew\r\n")
        (self.maildir_path / "cur" / "dup_base:2,S").write_bytes(
            b"Subject: Cur\r\n\r\nCur\r\n"
        )
        mutations: list[str] = []
        mbox = MaildirMailbox(
            self.maildir_path,
            uidmap_path=self.uidmap_path,
            on_mutate=mutations.append,
        )
        mbox.refresh()
        self.assertEqual(mutations, [])
        fetched = mbox.fetch(imap4.MessageSet(1), uid=0)
        self.assertEqual(len(fetched), 1)
        self.assertIn(b"Subject: Cur", fetched[0][1].open().read())
        self.assertEqual(fetched[0][1].getFlags(), ["\\Seen"])
        mbox.destroy()

    def test_store_atomic_preserves_bytes_mtime_and_idempotent(self) -> None:
        raw = b"Subject: CRLF\r\nMessage-ID: <crlf@localhost>\r\n\r\nLine1\r\nLine2\r\n"
        msg_path = self.maildir_path / "new" / "msg_crlf"
        msg_path.write_bytes(raw)
        fixed_mtime = 1700000000
        os.utime(msg_path, (fixed_mtime, fixed_mtime))

        mutations: list[str] = []
        mbox = MaildirMailbox(
            self.maildir_path,
            uidmap_path=self.uidmap_path,
            on_mutate=mutations.append,
        )
        uid = mbox.getUID(1)
        res = mbox.store(imap4.MessageSet(uid), ["\\SEEN"], 1, uid=1)
        self.assertEqual(res, {1: ["\\Seen"]})
        self.assertEqual(mutations, ["store"])
        self.assertFalse(msg_path.exists())
        cur_file = self.maildir_path / "cur" / "msg_crlf:2,S"
        self.assertTrue(cur_file.exists())
        self.assertEqual(cur_file.read_bytes(), raw)
        self.assertEqual(int(cur_file.stat().st_mtime), fixed_mtime)

        # Idempotent re-store must not fire on_mutate.
        mbox.store(imap4.MessageSet(uid), ["\\Seen"], 1, uid=1)
        self.assertEqual(mutations, ["store"])

        # getInternalDate reflects file mtime.
        fetched = mbox.fetch(imap4.MessageSet(uid), uid=1)
        idate = fetched[0][1].getInternalDate()
        self.assertEqual(int(email.utils.mktime_tz(email.utils.parsedate_tz(idate))), fixed_mtime)  # type: ignore[arg-type]

        # Expunge descending sequence return.
        mbox.addMessage(io.BytesIO(b"Subject: Added\r\n\r\nBody\r\n"), flags=("\\Deleted",)).result
        mbox.store(imap4.MessageSet(uid), ["\\Deleted"], 1, uid=1)
        deleted = mbox.expunge()
        self.assertEqual(deleted, [2, 1])
        mbox.destroy()

    def test_add_message_bytesio_preserves_crlf_and_prune_seen(self) -> None:
        mbox = MaildirMailbox(self.maildir_path, uidmap_path=self.uidmap_path)
        raw = b"Subject: Raw\r\n\r\nA\r\nB\r\n"
        uid1 = mbox.addMessage(io.BytesIO(raw), flags=("\\Seen",)).result
        uid2 = mbox.addMessage(io.BytesIO(raw), flags=()).result

        fetched1 = mbox.fetch(imap4.MessageSet(uid1), uid=1)[0][1]
        self.assertEqual(fetched1.open().read(), raw)

        # Age both files; only uid1 (\Seen) should be pruned.
        old = time.time() - (45 * 86400)
        for p in (self.maildir_path / "cur").iterdir():
            os.utime(p, (old, old))

        removed = mbox.prune_seen(30)
        self.assertEqual(removed, 1)
        self.assertEqual(mbox.getMessageCount(), 1)
        self.assertEqual(mbox.getUID(1), uid2)
        mbox.destroy()
        self.assertTrue(self.maildir_path.exists())

    def test_maildir_operational_logging(self) -> None:
        with self.assertLogs("archive_of_our_inbox.backends.maildir_mailbox", level="INFO") as cm:
            mbox = MaildirMailbox(self.maildir_path, uidmap_path=self.uidmap_path)
            (self.maildir_path / "new" / "external_1").write_bytes(
                b"Subject: Ext\r\n\r\nHi\r\n"
            )
            mbox.refresh()
            uid = mbox.addMessage(b"Subject: Appended\r\n\r\nBody\r\n", flags=()).result
            mbox.store(imap4.MessageSet(uid), ["\\Seen", "\\Deleted"], 1, uid=1)
            mbox.expunge()

            old = time.time() - (45 * 86400)
            mbox.store(imap4.MessageSet(1), ["\\Seen"], 1, uid=0)
            for p in (self.maildir_path / "cur").iterdir():
                os.utime(p, (old, old))
            mbox.prune_seen(30)
            mbox.destroy()

        joined = "\n".join(cm.output)
        for expected in (
            "Maildir initialized uidmap",
            "Maildir scanned",
            "Maildir refresh",
            "Maildir append",
            "Maildir store",
            "Maildir expunge",
            "Maildir prune",
        ):
            self.assertIn(expected, joined)


if __name__ == "__main__":
    unittest.main()
