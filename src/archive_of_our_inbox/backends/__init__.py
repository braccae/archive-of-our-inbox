"""Mailbox and synchronization backends (SQLite, Maildir, and Git sync)."""

from archive_of_our_inbox.backends.git_sync import GitMaildirController
from archive_of_our_inbox.backends.maildir_mailbox import MaildirMailbox
from archive_of_our_inbox.backends.sqlite_mailbox import (
    MAIL_SCHEMA,
    MailStore,
    SqliteMailbox,
    connect_sqlite,
)

__all__ = [
    "GitMaildirController",
    "MAIL_SCHEMA",
    "MailStore",
    "MaildirMailbox",
    "SqliteMailbox",
    "connect_sqlite",
]
