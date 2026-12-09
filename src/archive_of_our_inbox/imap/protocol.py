"""Twisted IMAP4 server protocol overrides, read-only wrapper, and factory."""

from __future__ import annotations

import copy
import logging
from typing import Any

from twisted.internet import defer, protocol
from twisted.mail import imap4
from twisted.python import log
from twisted.python.compat import networkString
from zope.interface import implementer

logger = logging.getLogger(__name__)


def _decode_token(val: Any) -> str:
    if isinstance(val, (bytes, bytearray)):
        return bytes(val).decode("utf-8", errors="replace")
    return str(val)


def _format_tokens(obj: Any) -> str:
    if isinstance(obj, (bytes, bytearray)):
        return bytes(obj).decode("utf-8", errors="replace")
    if isinstance(obj, (list, tuple)):
        parts: list[str] = []
        for item in obj:
            if isinstance(item, (list, tuple)):
                parts.append(f"({_format_tokens(item)})")
            else:
                parts.append(_format_tokens(item))
        return " ".join(parts)
    return str(obj)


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

    def _peer_str(self) -> str:
        if self.transport is not None and hasattr(self.transport, "getPeer"):
            try:
                peer = self.transport.getPeer()
            except Exception:
                return "unknown"
            host = getattr(peer, "host", None)
            port = getattr(peer, "port", None)
            if host is not None and port is not None:
                return f"{host}:{port}"
            return str(peer)
        return "unknown"

    def _client_label(self) -> str:
        acct = getattr(getattr(self, "account", None), "name", None)
        if acct:
            return f"client={self._peer_str()} account={acct}"
        return f"client={self._peer_str()}"

    def connectionMade(self) -> None:
        super().connectionMade()
        logger.info("IMAP connect: %s", self._client_label())

    def dispatchCommand(
        self, tag: bytes, cmd: bytes, rest: bytes, uid: int | None = None
    ) -> None:
        cmd_str = _decode_token(cmd).upper()
        if cmd_str in ("LOGIN", "AUTHENTICATE"):
            logger.debug(
                "IMAP cmd: %s tag=%s cmd=%s args=<redacted>",
                self._client_label(),
                _decode_token(tag),
                cmd_str,
            )
        else:
            logger.debug(
                "IMAP cmd: %s tag=%s cmd=%s%s args=%r",
                self._client_label(),
                _decode_token(tag),
                "UID " if uid else "",
                cmd_str,
                _decode_token(rest).strip()[:120],
            )
        super().dispatchCommand(tag, cmd, rest, uid=uid)

    def capabilities(self) -> dict[bytes, list[bytes] | None]:
        cap = super().capabilities()
        cap.pop(b"IDLE", None)
        return cap

    def _cbSelectWork(self, mbox: Any, cmdName: bytes, tag: bytes) -> None:
        cmd_str = _decode_token(cmdName).upper()
        if mbox is None:
            logger.warning(
                "IMAP %s failed: %s (No such mailbox)", cmd_str, self._client_label()
            )
            self.sendNegativeResponse(tag, b"No such mailbox")
            return
        if "\\noselect" in [s.lower() for s in mbox.getFlags()]:
            logger.warning(
                "IMAP %s failed: %s (Mailbox cannot be selected)",
                cmd_str,
                self._client_label(),
            )
            self.sendNegativeResponse(tag, b"Mailbox cannot be selected")
            return

        flags = [networkString(flag) for flag in mbox.getFlags()]
        perm_flags = flags if mbox.isWriteable() else []
        msg_count = mbox.getMessageCount()
        uidvalidity = mbox.getUIDValidity()
        uidnext = mbox.getUIDNext()
        unseen_count = mbox.getUnseenCount() if hasattr(mbox, "getUnseenCount") else -1
        self.sendUntaggedResponse(b"%d EXISTS" % (msg_count,))
        self.sendUntaggedResponse(b"%d RECENT" % (mbox.getRecentCount(),))
        self.sendUntaggedResponse(b"FLAGS (" + b" ".join(flags) + b")")
        self.sendPositiveResponse(None, b"[UIDVALIDITY %d]" % (uidvalidity,))
        self.sendPositiveResponse(None, b"[UIDNEXT %d]" % (uidnext,))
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
        logger.info(
            "IMAP %s INBOX: %s mode=%s messages=%d unseen=%d uidvalidity=%d uidnext=%d",
            cmd_str,
            self._client_label(),
            rw_str.decode("ascii"),
            msg_count,
            unseen_count,
            uidvalidity,
            uidnext,
        )

    def do_APPEND(
        self,
        tag: bytes,
        mailbox: bytes,
        flags: list[bytes] | tuple[bytes, ...] | None,
        date: bytes | None,
        message: Any,
    ) -> None:
        logger.info(
            "IMAP APPEND: %s mailbox=%s flags=%s",
            self._client_label(),
            _decode_token(mailbox),
            [_decode_token(f) for f in (flags or ())],
        )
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

    def do_FETCH(
        self, tag: bytes, messages: Any, query: Any, uid: int = 0
    ) -> None:
        logger.info(
            "IMAP %sFETCH: %s messages=%s items=%s",
            "UID " if uid else "",
            self._client_label(),
            messages,
            [str(q) for q in (query or ())],
        )
        super().do_FETCH(tag, messages, query, uid=uid)

    def do_STORE(
        self, tag: bytes, messages: Any, mode: bytes, flags: list[bytes], uid: int = 0
    ) -> None:
        if not self.mbox.isWriteable():
            logger.warning(
                "IMAP %sSTORE rejected (read-only): %s messages=%s",
                "UID " if uid else "",
                self._client_label(),
                messages,
            )
            self.sendNegativeResponse(tag, b"Mailbox is read-only")
            return
        logger.info(
            "IMAP %sSTORE: %s messages=%s mode=%s flags=%s",
            "UID " if uid else "",
            self._client_label(),
            messages,
            _decode_token(mode),
            [_decode_token(f) for f in flags],
        )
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

        logger.info(
            "IMAP %sSEARCH: %s query=%r matched=%d",
            "UID " if uid else "",
            self._client_label(),
            _format_tokens(query),
            len(matched),
        )
        if matched:
            preview = b" ".join(matched[:20]).decode("ascii", errors="replace")
            suffix = "..." if len(matched) > 20 else ""
            logger.debug("IMAP SEARCH matched IDs: %s%s", preview, suffix)

        if matched:
            self.sendUntaggedResponse(b"SEARCH " + b" ".join(matched))
        else:
            # Always emit an untagged SEARCH line so imaplib returns [b""] instead of [None].
            self.sendUntaggedResponse(b"SEARCH")
        self.sendPositiveResponse(tag, b"SEARCH completed")

    def _ebSearch(self, failure: Any, tag: bytes) -> None:
        logger.error(
            "IMAP SEARCH failed: %s error=%s",
            self._client_label(),
            failure.getErrorMessage(),
        )
        self.sendBadResponse(tag, b"SEARCH failed: " + networkString(str(failure.value)))
        log.err(failure)

    def do_EXPUNGE(self, tag: bytes) -> None:
        if self.mbox.isWriteable():
            logger.info("IMAP EXPUNGE: %s", self._client_label())
        else:
            logger.warning("IMAP EXPUNGE rejected (read-only): %s", self._client_label())
        super().do_EXPUNGE(tag)

    def do_CLOSE(self, tag: bytes) -> None:
        logger.info("IMAP CLOSE: %s", self._client_label())
        super().do_CLOSE(tag)

    def do_STATUS(self, tag: bytes, mailbox: bytes, names: list[bytes]) -> None:
        logger.info(
            "IMAP STATUS: %s mailbox=%s items=%s",
            self._client_label(),
            _decode_token(mailbox),
            [_decode_token(n) for n in names],
        )
        super().do_STATUS(tag, mailbox, names)

    def do_LOGOUT(self, tag: bytes) -> None:
        logger.info("IMAP LOGOUT: %s", self._client_label())
        super().do_LOGOUT(tag)

    def sendBadResponse(self, tag: bytes | None = None, message: bytes = b"") -> None:
        logger.warning(
            "IMAP BAD response: %s tag=%s msg=%s",
            self._client_label(),
            _decode_token(tag) if tag else "*",
            _decode_token(message),
        )
        super().sendBadResponse(tag, message)

    def connectionLost(self, reason: Any) -> None:
        label = self._client_label()
        if self.mbox is not None:
            try:
                self.mbox.removeListener(self)
            except Exception:
                pass
            self.mbox = None
        super().connectionLost(reason)
        if reason is None:
            reason_text = "none"
        elif hasattr(reason, "getErrorMessage"):
            reason_text = reason.getErrorMessage()
        else:
            reason_text = str(reason)
        logger.info("IMAP disconnect: %s reason=%s", label, reason_text)

    # Twisted binds command dispatch tuples at class-creation time on IMAP4Server.
    auth_APPEND = (
        do_APPEND,
        imap4.IMAP4Server.arg_astring,
        imap4.IMAP4Server.opt_plist,
        imap4.IMAP4Server.opt_datetime,
        imap4.IMAP4Server.arg_literal,
    )
    select_APPEND = auth_APPEND
    select_FETCH = (
        do_FETCH,
        imap4.IMAP4Server.arg_seqset,
        imap4.IMAP4Server.arg_fetchatt,
    )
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
    select_EXPUNGE = (do_EXPUNGE,)
    select_CLOSE = (do_CLOSE,)
    auth_STATUS = (
        do_STATUS,
        imap4.IMAP4Server.arg_astring,
        imap4.IMAP4Server.arg_plist,
    )
    select_STATUS = auth_STATUS
    unauth_LOGOUT = (do_LOGOUT,)
    auth_LOGOUT = unauth_LOGOUT
    select_LOGOUT = unauth_LOGOUT


class IMAPServerFactory(protocol.ServerFactory):
    """Twisted ``ServerFactory`` binding ``portal`` onto each ``InboxIMAP4Server``."""

    protocol = InboxIMAP4Server

    def __init__(self, portal: Any) -> None:
        self.portal = portal

    def buildProtocol(self, addr: Any) -> InboxIMAP4Server:
        proto = self.protocol()
        proto.portal = self.portal
        return proto
