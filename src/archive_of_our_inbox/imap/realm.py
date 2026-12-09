"""Twisted cred checker, single-mailbox account, and username-routed realm."""

from __future__ import annotations

import logging
from collections.abc import Callable
from typing import Any

from twisted.cred import checkers, credentials, error, portal
from twisted.internet import defer
from twisted.mail import imap4
from zope.interface import implementer

from archive_of_our_inbox.imap.protocol import ReadOnlyMailbox

logger = logging.getLogger(__name__)


@implementer(checkers.ICredentialsChecker)
class AcceptAnyLogin:
    """Credential checker accepting any non-empty username/password pair.

    Account existence and authorization are enforced by :class:`MultiAccountRealm`.
    """

    credentialInterfaces = (credentials.IUsernamePassword,)

    def requestAvatarId(self, creds: credentials.IUsernamePassword) -> defer.Deferred[bytes]:
        return defer.succeed(creds.username)


class SingleMailboxAccount(imap4.MemoryAccount):
    """IMAP account exposing only ``INBOX`` with optional async pre-select hook."""

    def __init__(
        self,
        name: str,
        box: Any,
        *,
        on_select: Callable[[], Any] | None = None,
    ) -> None:
        super().__init__(name)
        self._box = box
        self.on_select = on_select
        self.addMailbox("INBOX", box)

    def select(self, name: str, readwrite: int = 1) -> defer.Deferred[Any] | Any:
        mbox = super().select(name, readwrite)
        if mbox is None:
            return None

        def _finalize(_result: Any = None) -> Any:
            if hasattr(mbox, "refresh"):
                mbox.refresh()
            return mbox if readwrite else ReadOnlyMailbox(mbox)

        if self.on_select is None:
            return _finalize()

        logger.debug("Running pre-select hook for account=%s", self.name)
        d = defer.maybeDeferred(self.on_select)

        def _on_err(failure: Any) -> None:
            logger.warning(
                "Pre-select hook failed for account %s; continuing with local mailbox: %s",
                self.name,
                failure.getErrorMessage(),
            )
            return None

        d.addErrback(_on_err)
        d.addCallback(_finalize)
        return d

    def delete(self, name: str) -> None:
        logger.warning("IMAP DELETE rejected for account=%s mailbox=%r", self.name, name)
        raise imap4.MailboxException("Deleting mailboxes is not permitted")

    def create(self, pathspec: str) -> bool:
        logger.warning("IMAP CREATE rejected for account=%s mailbox=%r", self.name, pathspec)
        raise imap4.MailboxException("Creating mailboxes is not permitted")

    def rename(self, oldname: str, newname: str) -> None:
        logger.warning(
            "IMAP RENAME rejected for account=%s old=%r new=%r",
            self.name,
            oldname,
            newname,
        )
        raise imap4.MailboxException("Renaming mailboxes is not permitted")


@implementer(portal.IRealm)
class MultiAccountRealm:
    """Routes IMAP logins by username to isolated virtual accounts."""

    def __init__(
        self,
        *,
        feeds_box: Any | None = None,
        subscriptions_box: Any | None = None,
        git_controller: Any | None = None,
        ephemeral_box: Any | None = None,
    ) -> None:
        self._accounts: dict[str, SingleMailboxAccount] = {}

        if feeds_box is not None:
            feeds_acc = SingleMailboxAccount("feeds", feeds_box)
            self._accounts["feeds"] = feeds_acc
            self._accounts["feeds@localhost"] = feeds_acc

        if subscriptions_box is not None:
            on_select = (
                git_controller.pull_if_clean if git_controller is not None else None
            )
            subs_acc = SingleMailboxAccount(
                "subscriptions", subscriptions_box, on_select=on_select
            )
            self._accounts["subscriptions"] = subs_acc
            self._accounts["subscriptions@localhost"] = subs_acc

        if ephemeral_box is not None:
            eph_acc = SingleMailboxAccount("ephemeral", ephemeral_box)
            self._accounts["ephemeral"] = eph_acc
            self._accounts["ephemeral@localhost"] = eph_acc

    def requestAvatar(
        self, avatarId: bytes | str, mind: Any, *interfaces: Any
    ) -> tuple[Any, SingleMailboxAccount, Callable[[], None]]:
        if imap4.IAccount not in interfaces:
            raise NotImplementedError("Only imap4.IAccount is supported")

        user = (
            avatarId.decode("utf-8", "ignore")
            if isinstance(avatarId, bytes)
            else str(avatarId)
        ).strip().lower()

        account = self._accounts.get(user)
        if account is None:
            logger.warning("IMAP login rejected: unknown or disabled account %r", user)
            raise error.UnauthorizedLogin(f"Unknown or disabled account: {user}")

        logger.info("IMAP login accepted: user=%r account=%s", user, account.name)
        return imap4.IAccount, account, lambda: None
