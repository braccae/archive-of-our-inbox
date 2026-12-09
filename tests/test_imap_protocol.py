"""Unit tests for InboxIMAP4Server protocol overrides, Realm routing, and TLS."""

from __future__ import annotations

import os
import tempfile
import unittest
from pathlib import Path

from twisted.cred import error, portal
from twisted.internet.testing import StringTransport
from twisted.mail import imap4

from archive_of_our_inbox.backends.maildir_mailbox import MaildirMailbox
from archive_of_our_inbox.backends.sqlite_mailbox import SqliteMailbox
from archive_of_our_inbox.config import TLSConfig, load_config
from archive_of_our_inbox.imap.protocol import IMAPServerFactory, InboxIMAP4Server
from archive_of_our_inbox.imap.realm import AcceptAnyLogin, MultiAccountRealm
from archive_of_our_inbox.imap.tls import build_tls_options


def _make_session(
    realm: MultiAccountRealm,
) -> tuple[InboxIMAP4Server, StringTransport]:
    auth_portal = portal.Portal(realm, [AcceptAnyLogin()])
    factory = IMAPServerFactory(auth_portal)
    proto = factory.buildProtocol(None)
    transport = StringTransport()
    proto.makeConnection(transport)
    transport.clear()
    return proto, transport


def _send(proto: InboxIMAP4Server, transport: StringTransport, line: bytes) -> bytes:
    transport.clear()
    proto.dataReceived(line + b"\r\n")
    return transport.value()


class IMAPProtocolTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.feeds_box = SqliteMailbox(self.root / "mail.sqlite")
        self.subs_box = MaildirMailbox(self.root / "Maildir")
        self.realm = MultiAccountRealm(
            feeds_box=self.feeds_box,
            subscriptions_box=self.subs_box,
        )

    def tearDown(self) -> None:
        self.feeds_box.destroy()
        self.subs_box.destroy()
        self.tmp.cleanup()

    def test_capabilities_omit_idle(self) -> None:
        proto, transport = _make_session(self.realm)
        out = _send(proto, transport, b"A1 CAPABILITY")
        self.assertIn(b"OK CAPABILITY", out)
        self.assertNotIn(b"IDLE", out)

    def test_append_without_and_with_flags(self) -> None:
        proto, transport = _make_session(self.realm)
        self.assertIn(b"OK LOGIN", _send(proto, transport, b'A1 LOGIN "feeds@localhost" "pw"'))

        raw1 = b"Subject: One\r\nMessage-ID: <1@localhost>\r\n\r\nHello\r\n"
        out = _send(proto, transport, b"A2 APPEND INBOX {%d}" % len(raw1))
        self.assertIn(b"+ Ready for", out)
        transport.clear()
        proto.dataReceived(raw1 + b"\r\n")
        self.assertIn(b"A2 OK APPEND complete", transport.value())

        raw2 = b"Subject: Two\r\nMessage-ID: <2@localhost>\r\n\r\nWorld\r\n"
        out = _send(proto, transport, b"A3 APPEND INBOX (\\Seen) {%d}" % len(raw2))
        self.assertIn(b"+ Ready for", out)
        transport.clear()
        proto.dataReceived(raw2 + b"\r\n")
        self.assertIn(b"A3 OK APPEND complete", transport.value())
        self.assertEqual(self.feeds_box.getMessageCount(), 2)
        self.assertEqual(self.feeds_box.getUnseenCount(), 1)

    def test_search_unseen_empty_emits_untagged_search(self) -> None:
        proto, transport = _make_session(self.realm)
        _send(proto, transport, b'A1 LOGIN "feeds@localhost" "pw"')
        _send(proto, transport, b"A2 SELECT INBOX")

        out = _send(proto, transport, b"A3 SEARCH UNSEEN")
        self.assertIn(b"* SEARCH\r\n", out)
        self.assertIn(b"A3 OK SEARCH completed", out)

        out_uid = _send(proto, transport, b"A4 UID SEARCH UNSEEN")
        self.assertIn(b"* SEARCH\r\n", out_uid)
        self.assertIn(b"A4 OK SEARCH completed", out_uid)

    def test_examine_is_readonly_and_disconnect_preserves_mailbox(self) -> None:
        self.feeds_box.addMessage(b"Subject: Test\r\nMessage-ID: <ex@localhost>\r\n\r\nBody\r\n")
        proto, transport = _make_session(self.realm)
        _send(proto, transport, b'A1 LOGIN "feeds@localhost" "pw"')
        sel = _send(proto, transport, b"A2 EXAMINE INBOX")
        self.assertIn(b"[READ-ONLY] EXAMINE successful", sel)

        store_resp = _send(proto, transport, b"A3 STORE 1 +FLAGS (\\Seen)")
        self.assertIn(b"A3 NO", store_resp)

        close_resp = _send(proto, transport, b"A4 CLOSE")
        self.assertIn(b"A4 OK", close_resp)
        proto.connectionLost(None)

        # Underlying shared mailbox must remain open and writable.
        self.assertEqual(self.feeds_box.isWriteable(), 1)
        self.assertEqual(self.feeds_box.getMessageCount(), 1)
        self.assertEqual(self.feeds_box.getUnseenCount(), 1)

    def test_delete_create_rename_rejected(self) -> None:
        proto, transport = _make_session(self.realm)
        _send(proto, transport, b'A1 LOGIN "feeds@localhost" "pw"')
        self.assertIn(b"A2 NO", _send(proto, transport, b"A2 DELETE INBOX"))
        self.assertIn(b"A3 NO", _send(proto, transport, b"A3 CREATE Foo"))
        self.assertIn(b"A4 NO", _send(proto, transport, b"A4 RENAME INBOX Bar"))

    def test_realm_rejects_unknown_and_disabled_accounts(self) -> None:
        partial_realm = MultiAccountRealm(feeds_box=self.feeds_box, subscriptions_box=None)
        with self.assertRaises(error.UnauthorizedLogin):
            partial_realm.requestAvatar(b"unknown@localhost", None, imap4.IAccount)
        with self.assertRaises(error.UnauthorizedLogin):
            partial_realm.requestAvatar(b"subscriptions@localhost", None, imap4.IAccount)
        with self.assertRaises(error.UnauthorizedLogin):
            partial_realm.requestAvatar(b"ephemeral@localhost", None, imap4.IAccount)

        iface, account, _logout = partial_realm.requestAvatar(
            b"FEEDS@LOCALHOST", None, imap4.IAccount
        )
        self.assertIs(iface, imap4.IAccount)
        self.assertEqual(account.name, "feeds")

    def test_tls_config_and_cert_out(self) -> None:
        with self.assertRaises(ValueError):
            TLSConfig(enabled=True, cert_path=self.root / "only.crt", key_path=None)
        with self.assertRaises(ValueError):
            build_tls_options(
                TLSConfig(enabled=True, cert_path=None, key_path=self.root / "only.key")
            )

        self.assertIsNone(build_tls_options(TLSConfig(enabled=False)))

        cert_out = self.root / "ephemeral.crt"
        opts = build_tls_options(TLSConfig(enabled=True, cert_out_path=cert_out))
        self.assertIsNotNone(opts)
        self.assertTrue(cert_out.exists())
        self.assertIn(b"BEGIN CERTIFICATE", cert_out.read_bytes())
        self.assertEqual(os.stat(cert_out).st_mode & 0o777, 0o644)

    def test_config_validation_requires_backend_and_port_defaults(self) -> None:
        cfg_plain = load_config({"IMAP_TLS": "false"})
        self.assertEqual(cfg_plain.imap_port, 1143)
        cfg_tls = load_config({"IMAP_TLS": "true"})
        self.assertEqual(cfg_tls.imap_port, 993)

        cfg_none = load_config({"FEEDS_ENABLED": "false", "SUBSCRIPTIONS_ENABLED": "false"})
        with self.assertRaises(ValueError):
            cfg_none.validate_for_serve()

        self.assertEqual(load_config({}).log_level, "INFO")
        self.assertEqual(load_config({"LOG_LEVEL": "debug"}).log_level, "DEBUG")
        with self.assertRaises(ValueError):
            load_config({"LOG_LEVEL": "verbose"})

    def test_imap_logging_operations_and_credential_redaction(self) -> None:
        with self.assertLogs("archive_of_our_inbox.imap", level="DEBUG") as cm:
            bad_proto, bad_transport = _make_session(self.realm)
            _send(bad_proto, bad_transport, b'A1 LOGIN "unknown@localhost" "secret-bad-pw"')
            bad_proto.connectionLost(None)

            proto, transport = _make_session(self.realm)
            _send(proto, transport, b'A1 LOGIN "feeds@localhost" "secret-good-pw"')
            _send(proto, transport, b"A2 SELECT INBOX")

            raw = b"Subject: Logged\r\nMessage-ID: <logged@localhost>\r\n\r\nBody\r\n"
            _send(proto, transport, b"A3 APPEND INBOX {%d}" % len(raw))
            transport.clear()
            proto.dataReceived(raw + b"\r\n")

            _send(proto, transport, b"A4 UID SEARCH UNSEEN")
            _send(proto, transport, b"A5 UID STORE 1 +FLAGS (\\Seen \\Deleted)")
            _send(proto, transport, b"A6 STATUS INBOX (MESSAGES UNSEEN)")
            _send(proto, transport, b"A7 EXPUNGE")
            _send(proto, transport, b"A8 CLOSE")
            _send(proto, transport, b"A9 LOGOUT")
            proto.connectionLost(None)

            # Test UID FETCH on a separate session because Twisted's cooperative
            # spewMessage blocks the StringTransport protocol when no reactor runs.
            self.feeds_box.addMessage(b"Subject: Fetch\r\nMessage-ID: <f@localhost>\r\n\r\nBody\r\n")
            fetch_proto, fetch_transport = _make_session(self.realm)
            _send(fetch_proto, fetch_transport, b'B1 LOGIN "feeds@localhost" "secret-fetch-pw"')
            _send(fetch_proto, fetch_transport, b"B2 SELECT INBOX")
            _send(fetch_proto, fetch_transport, b"B3 UID FETCH 2 (BODY.PEEK[])")
            fetch_proto.connectionLost(None)

        joined = "\n".join(cm.output)
        self.assertNotIn("secret-bad-pw", joined)
        self.assertNotIn("secret-good-pw", joined)
        self.assertNotIn("secret-fetch-pw", joined)
        for expected in (
            "IMAP connect:",
            "IMAP login rejected:",
            "IMAP login accepted:",
            "IMAP SELECT INBOX:",
            "IMAP APPEND:",
            "IMAP UID SEARCH:",
            "IMAP UID FETCH:",
            "IMAP UID STORE:",
            "IMAP STATUS:",
            "IMAP EXPUNGE:",
            "IMAP CLOSE:",
            "IMAP LOGOUT:",
            "IMAP disconnect:",
        ):
            self.assertIn(expected, joined)


if __name__ == "__main__":
    unittest.main()
