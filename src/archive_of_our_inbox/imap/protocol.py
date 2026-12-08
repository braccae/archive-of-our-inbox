"""Twisted IMAP4 server protocol overrides, read-only wrapper, and factory."""

from __future__ import annotations

import copy
from typing import Any

from twisted.internet import defer, protocol
from twisted.mail import imap4
from twisted.python import log
from twisted.python.compat import networkString
from zope.interface import implementer


@implementer(imap4.IMailbox, imap4.IMailboxInfo)
class ReadOnlyMailbox:
    """Read-only wrapper returned for ``EXAMINE`` commands."""

    def __init__(self, mbox: Any) -> None:
        self._mbox = mbox

    def isWriteable(self) -> int:
        return 0

    def store(self, messages: Any, flags: Any, mode: int, uid: int = 0) -> Any:
        raise imap4.ReadOnlyMailbox("Mailbox is read-only")

    def expunge(self) -> list[int]:
        return []

    def destroy(self) -> None:
        # Never close or destroy the underlying shared mailbox when an EXAMINE handle ends.
        return None

    def __getattr__(self, name: str) -> Any:
        return getattr(self._mbox, name)


class InboxIMAP4Server(imap4.IMAP4Server):
    """Customized Twisted IMAP4Server fixing IDLE, APPEND, SEARCH, SELECT, and cleanup."""

    def capabilities(self) -> dict[bytes, list[bytes] | None]:
        cap = super().capabilities()
        cap.pop(b"IDLE", None)
        return cap

    def _cbSelectWork(self, mbox: Any, cmdName: bytes, tag: bytes) -> None:
        if mbox is None:
            self.sendNegativeResponse(tag, b"No such mailbox")
            return
        if "\\noselect" in [s.lower() for s in mbox.getFlags()]:
            self.sendNegativeResponse(tag, b"Mailbox cannot be selected")
            return

        flags = [networkString(flag) for flag in mbox.getFlags()]
        perm_flags = flags if mbox.isWriteable() else []
        self.sendUntaggedResponse(b"%d EXISTS" % (mbox.getMessageCount(),))
        self.sendUntaggedResponse(b"%d RECENT" % (mbox.getRecentCount(),))
        self.sendUntaggedResponse(b"FLAGS (" + b" ".join(flags) + b")")
        self.sendPositiveResponse(None, b"[UIDVALIDITY %d]" % (mbox.getUIDValidity(),))
        self.sendPositiveResponse(None, b"[UIDNEXT %d]" % (mbox.getUIDNext(),))
        self.sendPositiveResponse(None, b"[PERMANENTFLAGS (" + b" ".join(perm_flags) + b")]")
        if hasattr(mbox, "getFirstUnseen"):
            first_unseen = int(mbox.getFirstUnseen() or 0)
            if first_unseen > 0:
                self.sendPositiveResponse(None, b"[UNSEEN %d]" % (first_unseen,))

        rw_str = b"READ-WRITE" if mbox.isWriteable() else b"READ-ONLY"
        mbox.addListener(self)
        self.sendPositiveResponse(tag, b"[" + rw_str + b"] " + cmdName + b" successful")
        self.state = "select"
        self.mbox = mbox

    def do_APPEND(
        self,
        tag: bytes,
        mailbox: bytes,
        flags: list[bytes] | tuple[bytes, ...] | None,
        date: bytes | None,
        message: Any,
    ) -> None:
        super().do_APPEND(tag, mailbox, flags or (), date, message)

    def _cbAppendGotMailbox(
        self,
        mbox: Any,
        tag: bytes,
        flags: list[bytes] | tuple[bytes, ...] | None,
        date: bytes | None,
        message: Any,
    ) -> None:
        super()._cbAppendGotMailbox(mbox, tag, flags or (), date, message)

    def do_STORE(
        self, tag: bytes, messages: Any, mode: bytes, flags: list[bytes], uid: int = 0
    ) -> None:
        if not self.mbox.isWriteable():
            self.sendNegativeResponse(tag, b"Mailbox is read-only")
            return
        super().do_STORE(tag, messages, mode, flags, uid=uid)

    def do_SEARCH(
        self, tag: bytes, charset: bytes | None, query: list[Any], uid: int = 0
    ) -> None:
        msg_set = imap4.parseIdList(b"1:*")
        d = defer.maybeDeferred(self.mbox.fetch, msg_set, uid=uid)
        d.addCallback(self._finishSearch, tag, query, uid)
        d.addErrback(self._ebSearch, tag)

    def _finishSearch(
        self, result: Any, tag: bytes, query: list[Any], uid: int
    ) -> None:
        items = list(result)
        matched: list[bytes] = []
        if items:
            last_seq = items[-1][0]
            last_uid = items[-1][1].getUID()
            for seq_id, msg in items:
                if self._searchFilter(copy.deepcopy(query), seq_id, msg, last_seq, last_uid):
                    matched.append(b"%d" % (msg.getUID() if uid else seq_id,))

        if matched:
            self.sendUntaggedResponse(b"SEARCH " + b" ".join(matched))
        else:
            # Always emit an untagged SEARCH line so imaplib returns [b""] instead of [None].
            self.sendUntaggedResponse(b"SEARCH")
        self.sendPositiveResponse(tag, b"SEARCH completed")

    def _ebSearch(self, failure: Any, tag: bytes) -> None:
        self.sendBadResponse(tag, b"SEARCH failed: " + networkString(str(failure.value)))
        log.err(failure)

    def connectionLost(self, reason: Any) -> None:
        if self.mbox is not None:
            try:
                self.mbox.removeListener(self)
            except Exception:
                pass
            self.mbox = None
        super().connectionLost(reason)

    # Twisted binds command dispatch tuples at class-creation time on IMAP4Server.
    auth_APPEND = (
        do_APPEND,
        imap4.IMAP4Server.arg_astring,
        imap4.IMAP4Server.opt_plist,
        imap4.IMAP4Server.opt_datetime,
        imap4.IMAP4Server.arg_literal,
    )
    select_APPEND = auth_APPEND
    select_SEARCH = (
        do_SEARCH,
        imap4.IMAP4Server.opt_charset,
        imap4.IMAP4Server.arg_searchkeys,
    )
    select_STORE = (
        do_STORE,
        imap4.IMAP4Server.arg_seqset,
        imap4.IMAP4Server.arg_atom,
        imap4.IMAP4Server.arg_flaglist,
    )


class IMAPServerFactory(protocol.ServerFactory):
    """Twisted ``ServerFactory`` binding ``portal`` onto each ``InboxIMAP4Server``."""

    protocol = InboxIMAP4Server

    def __init__(self, portal: Any) -> None:
        self.portal = portal

    def buildProtocol(self, addr: Any) -> InboxIMAP4Server:
        proto = self.protocol()
        proto.portal = self.portal
        return proto
