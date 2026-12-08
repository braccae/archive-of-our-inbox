"""End-to-end IMAPS subprocess integration tests for feeds and subscriptions accounts."""

from __future__ import annotations

import email.message
import email.policy
import imaplib
import json
import os
import socket
import ssl
import subprocess
import sys
import tempfile
import time
import unittest
from pathlib import Path

from archive_of_our_inbox.backends.sqlite_mailbox import MailStore


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_for_port(host: str, port: int, timeout: float = 15.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        try:
            with socket.create_connection((host, port), timeout=0.5):
                return
        except OSError:
            time.sleep(0.1)
    raise TimeoutError(f"Server did not listen on {host}:{port} within {timeout}s")


def _git(cwd: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", "-c", f"safe.directory={cwd}", *args],
        cwd=cwd,
        env={
            "PATH": os.environ.get("PATH", "/usr/local/bin:/usr/bin:/bin"),
            "GIT_TERMINAL_PROMPT": "0",
            "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": "/dev/null",
            "GIT_AUTHOR_NAME": "Integration Test",
            "GIT_AUTHOR_EMAIL": "test@localhost",
            "GIT_COMMITTER_NAME": "Integration Test",
            "GIT_COMMITTER_EMAIL": "test@localhost",
        },
        capture_output=True,
        text=True,
        check=True,
    )


def _ssl_context() -> ssl.SSLContext:
    ctx = ssl.create_default_context()
    ctx.check_hostname = False
    ctx.verify_mode = ssl.CERT_NONE
    return ctx


class UnifiedServerIntegrationTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.mail_db = self.root / "feeds" / "mail.sqlite"
        self.state_db = self.root / "feeds" / "state.sqlite"
        self.status_file = self.root / "feeds" / "status.json"
        self.feeds_dir = self.root / "feeds_cfg"
        self.feeds_dir.mkdir(parents=True)

        self.bare_remote = self.root / "remote.git"
        self.bare_remote.mkdir()
        _git(self.bare_remote, "init", "--bare", "-b", "main")

        # Seed remote with one initial Maildir message from a peer clone.
        self.peer_clone = self.root / "peer_clone"
        _git(self.root, "clone", str(self.bare_remote), str(self.peer_clone))
        (self.peer_clone / "Maildir" / "new").mkdir(parents=True, exist_ok=True)
        (self.peer_clone / "Maildir" / "new" / "sub_seed_1").write_bytes(
            b"Subject: Seed Sub\r\nMessage-ID: <sub1@localhost>\r\n\r\nInitial subscription\r\n"
        )
        _git(self.peer_clone, "add", "Maildir")
        _git(self.peer_clone, "commit", "-m", "seed maildir")
        _git(self.peer_clone, "push", "-u", "origin", "main")

        self.git_repo = self.root / "subscriptions"
        # Seed SQLite feeds mailbox with one unseen message.
        store = MailStore(self.mail_db)
        msg = email.message.EmailMessage(policy=email.policy.SMTP)
        msg["From"] = "Archive of Our Inbox <feeds@localhost>"
        msg["To"] = "feeds@localhost"
        msg["Subject"] = "[AO3] Integration Work"
        msg["Message-ID"] = "<feed-work-1@localhost>"
        msg.set_content("Story URL: https://archiveofourown.org/works/10001\n")
        store.add(msg)
        store.close()

        self.procs: list[subprocess.Popen[str]] = []

    def tearDown(self) -> None:
        for proc in self.procs:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            if proc.stdout is not None:
                proc.stdout.close()
        self.tmp.cleanup()

    def _start_server(self, port: int) -> subprocess.Popen[str]:
        env = os.environ.copy()
        env.update(
            {
                "IMAP_HOST": "127.0.0.1",
                "IMAP_PORT": str(port),
                "IMAP_TLS": "true",
                "FEEDS_ENABLED": "true",
                "FEEDS_DIR": str(self.feeds_dir),
                "STATE_DB": str(self.state_db),
                "MAIL_DB": str(self.mail_db),
                "STATUS_FILE": str(self.status_file),
                "SUBSCRIPTIONS_ENABLED": "true",
                "GIT_REPO": str(self.git_repo),
                "GIT_REMOTE": str(self.bare_remote),
                "GIT_BRANCH": "main",
                "GIT_SYNC_DELAY": "3600",
                "GIT_AUTHOR_NAME": "Archive of Our Inbox",
                "GIT_AUTHOR_EMAIL": "archive-of-our-inbox@localhost",
            }
        )
        proc = subprocess.Popen(
            [sys.executable, "-m", "archive_of_our_inbox", "serve", "--imap-only"],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
        )
        self.procs.append(proc)
        _wait_for_port("127.0.0.1", port)
        return proc

    def test_end_to_end_imaps_both_accounts_sigterm_and_restart(self) -> None:
        port = _free_port()
        proc = self._start_server(port)
        ctx = _ssl_context()

        # Unknown account must fail login.
        with imaplib.IMAP4_SSL("127.0.0.1", port, ssl_context=ctx) as client:
            self.assertNotIn("IDLE", client.capabilities)
            with self.assertRaises(imaplib.IMAP4.error):
                client.login("unknown@localhost", "password")

        # feeds@localhost flow.
        with imaplib.IMAP4_SSL("127.0.0.1", port, ssl_context=ctx) as client:
            client.login("feeds@localhost", "password")
            typ, sel_data = client.select("INBOX")
            self.assertEqual(typ, "OK")
            self.assertEqual(sel_data[0], b"1")
            _, uidvalidity_line = client.response("UIDVALIDITY")
            feeds_uv = uidvalidity_line[0]

            typ, search_data = client.uid("SEARCH", None, "UNSEEN")
            self.assertEqual(typ, "OK")
            self.assertEqual(search_data, [b"1"])

            typ, fetch_data = client.uid("FETCH", b"1", "(BODY.PEEK[])")
            self.assertEqual(typ, "OK")
            self.assertIn(b"https://archiveofourown.org/works/10001", fetch_data[0][1])

            typ, _ = client.uid("STORE", b"1", "+FLAGS", "(\\SEEN)")
            self.assertEqual(typ, "OK")

            typ, empty_search = client.uid("SEARCH", None, "UNSEEN")
            self.assertEqual(typ, "OK")
            self.assertEqual(empty_search, [b""])

            typ, _ = client.select("INBOX", readonly=True)
            self.assertEqual(typ, "OK")
            client.logout()

        # While server is running, push a second Maildir file from peer clone.
        live_raw = b"Subject: Live Push\r\nMessage-ID: <sub2@localhost>\r\n\r\nLive body\r\n"
        (self.peer_clone / "Maildir" / "new" / "sub_live_2").write_bytes(live_raw)
        _git(self.peer_clone, "add", "Maildir")
        _git(self.peer_clone, "commit", "-m", "live remote mail")
        _git(self.peer_clone, "push", "origin", "main")

        # subscriptions@localhost flow.
        with imaplib.IMAP4_SSL("127.0.0.1", port, ssl_context=ctx) as client:
            client.login("subscriptions@localhost", "password")
            typ, sel_data = client.select("INBOX")
            self.assertEqual(typ, "OK")
            self.assertEqual(sel_data[0], b"2")
            _, uidvalidity_line = client.response("UIDVALIDITY")
            subs_uv = uidvalidity_line[0]

            typ, uids = client.uid("SEARCH", None, "UNSEEN")
            self.assertEqual(typ, "OK")
            self.assertEqual(uids, [b"1 2"])

            typ, fetched = client.uid("FETCH", b"2", "(BODY.PEEK[])")
            self.assertEqual(typ, "OK")
            self.assertEqual(fetched[0][1], live_raw)

            typ, _ = client.uid("STORE", b"2", "+FLAGS", "(\\SEEN)")
            self.assertEqual(typ, "OK")
            self.assertFalse((self.git_repo / "Maildir" / "new" / "sub_live_2").exists())
            self.assertTrue((self.git_repo / "Maildir" / "cur" / "sub_live_2:2,S").exists())

            appended = b"Subject: Appended\r\nMessage-ID: <app@localhost>\r\n\r\nAppended\r\n"
            typ, _ = client.append("INBOX", None, None, appended)
            self.assertEqual(typ, "OK")

            typ, del_resp = client.delete("INBOX")
            self.assertEqual(typ, "NO")
            self.assertTrue(del_resp)
            client.logout()

        # SIGTERM flushes Git commit & push cleanly and exits 0.
        proc.terminate()
        rc = proc.wait(timeout=20)
        self.assertEqual(rc, 0, proc.stdout.read() if proc.stdout else "")

        # Verify pushed commit on bare remote via peer pull.
        _git(self.peer_clone, "pull", "--rebase", "origin", "main")
        last_author = _git(self.peer_clone, "log", "-1", "--format=%an <%ae>").stdout.strip()
        self.assertEqual(last_author, "Archive of Our Inbox <archive-of-our-inbox@localhost>")
        self.assertTrue((self.peer_clone / "Maildir" / "cur" / "sub_live_2:2,S").exists())
        self.assertEqual(_git(self.git_repo, "status", "--porcelain").stdout.strip(), "")
        self.assertEqual(_git(self.git_repo, "ls-files", ".uidmap.json").stdout.strip(), "")

        # Restart on same data dirs and verify UIDVALIDITY, UIDs, and \Seen flags persist.
        port2 = _free_port()
        proc2 = self._start_server(port2)
        with imaplib.IMAP4_SSL("127.0.0.1", port2, ssl_context=ctx) as client:
            client.login("feeds@localhost", "password")
            client.select("INBOX")
            self.assertEqual(client.response("UIDVALIDITY")[1][0], feeds_uv)
            self.assertEqual(client.uid("SEARCH", None, "UNSEEN")[1], [b""])
            client.logout()

        with imaplib.IMAP4_SSL("127.0.0.1", port2, ssl_context=ctx) as client:
            client.login("subscriptions@localhost", "password")
            typ, sel2 = client.select("INBOX")
            self.assertEqual(typ, "OK")
            self.assertEqual(sel2[0], b"3")
            self.assertEqual(client.response("UIDVALIDITY")[1][0], subs_uv)
            # sub_seed_1 (UID 1) and appended (UID 3) remain unseen; sub_live_2 (UID 2) stays \Seen.
            self.assertEqual(client.uid("SEARCH", None, "UNSEEN")[1], [b"1 3"])
            client.logout()

        proc2.terminate()
        self.assertEqual(proc2.wait(timeout=20), 0)


if __name__ == "__main__":
    unittest.main()
