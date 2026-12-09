"""Persistent Maildir-backed Twisted IMailbox with atomic .uidmap.json tracking."""

from __future__ import annotations

import json
import logging
import mailbox
import os
import time
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from twisted.internet import defer
from twisted.mail import imap4
from zope.interface import implementer

from archive_of_our_inbox.imap.flags import (
    MAILBOX_FLAGS,
    REV_FLAG_MAP,
    flags_to_letters,
    letters_to_imap,
    letters_to_str,
)
from archive_of_our_inbox.imap.mime import BaseIMAPMessage, parse_imap_date

logger = logging.getLogger(__name__)


@dataclass
class _DiskEntry:
    base: str
    path: Path
    flags: str
    in_cur: bool
    all_paths: list[Path] = field(default_factory=list)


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


@implementer(imap4.IMailbox, imap4.IMailboxInfo)
class MaildirMailbox:
    """Twisted ``IMailbox`` backed by a Maildir directory and ``.uidmap.json``."""

    def __init__(
        self,
        path: Path,
        uidmap_path: Path | None = None,
        *,
        on_mutate: Callable[[str], Any] | None = None,
        git_controller: Any | None = None,
    ) -> None:
        self.path = Path(path)
        for sub in ("cur", "new", "tmp"):
            (self.path / sub).mkdir(parents=True, exist_ok=True)
        # stdlib mailbox.Maildir skips creating subdirs if self.path already exists.
        self.md = mailbox.Maildir(str(self.path), create=True)

        self.uidmap_path = (
            Path(uidmap_path)
            if uidmap_path is not None
            else self.path.parent / ".uidmap.json"
        )
        self.on_mutate = on_mutate
        self.git_controller = git_controller
        self.listeners: list[Any] = []

        self.uidvalidity: int = 1
        self.next_uid: int = 1
        self.uids: dict[str, int] = {}
        self._entries: list[tuple[int, int, _DiskEntry]] = []
        self._initialized: bool = False

        self._load_or_init_uidmap()
        if self.git_controller is not None:
            self.git_controller.ensure_uidmap_excluded()
        self.refresh()

    def _save_uidmap(self) -> None:
        self.uidmap_path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "uidvalidity": self.uidvalidity,
            "next_uid": self.next_uid,
            "uids": self.uids,
        }
        tmp_path = self.uidmap_path.parent / f".{self.uidmap_path.name}.tmp.{os.getpid()}"
        with open(tmp_path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle, indent=2, sort_keys=True)
            handle.write("\n")
        os.replace(tmp_path, self.uidmap_path)

    def _load_or_init_uidmap(self) -> None:
        loaded: dict[str, Any] | None = None
        if self.uidmap_path.exists():
            try:
                raw_obj = json.loads(self.uidmap_path.read_text(encoding="utf-8"))
                if (
                    isinstance(raw_obj, dict)
                    and isinstance(raw_obj.get("uidvalidity"), int)
                    and isinstance(raw_obj.get("next_uid"), int)
                    and isinstance(raw_obj.get("uids"), dict)
                ):
                    loaded = raw_obj
            except (OSError, ValueError, TypeError) as exc:
                logger.warning("Reinitializing corrupt uidmap at %s: %s", self.uidmap_path, exc)

        if loaded is None:
            self.uidvalidity = (int(time.time()) & 0x7FFFFFFF) or 1
            self.next_uid = 1
            self.uids = {}
            self._save_uidmap()
            logger.info(
                "Maildir initialized uidmap at %s (uidvalidity=%d)",
                self.uidmap_path,
                self.uidvalidity,
            )
            return

        self.uidvalidity = int(loaded["uidvalidity"]) or 1
        self.uids = {
            str(k): int(v)
            for k, v in loaded["uids"].items()
            if isinstance(k, str) and isinstance(v, int) and int(v) > 0
        }
        min_next = max(self.uids.values(), default=0) + 1
        self.next_uid = max(int(loaded["next_uid"]), min_next)
        if self.next_uid != int(loaded["next_uid"]) or len(self.uids) != len(loaded["uids"]):
            self._save_uidmap()
        logger.debug(
            "Maildir loaded uidmap %s (uidvalidity=%d, next_uid=%d, tracked=%d)",
            self.uidmap_path,
            self.uidvalidity,
            self.next_uid,
            len(self.uids),
        )

    def _scan_maildir(self) -> dict[str, _DiskEntry]:
        entries: dict[str, _DiskEntry] = {}
        # Scan new/ before cur/ so cur/ always takes precedence if a base exists in both.
        for sub in ("new", "cur"):
            subdir = self.path / sub
            if not subdir.is_dir():
                continue
            for name in sorted(os.listdir(subdir)):
                if name.startswith("."):
                    continue
                item_path = subdir / name
                if not item_path.is_file():
                    continue
                if ":2," in name:
                    base, flag_part = name.split(":2,", 1)
                    flags = letters_to_str(ch for ch in flag_part if ch in REV_FLAG_MAP)
                else:
                    base = name
                    flags = ""
                existing = entries.get(base)
                if existing is None:
                    entries[base] = _DiskEntry(
                        base=base,
                        path=item_path,
                        flags=flags,
                        in_cur=(sub == "cur"),
                        all_paths=[item_path],
                    )
                else:
                    existing.all_paths.append(item_path)
                    existing.path = item_path
                    existing.flags = flags
                    existing.in_cur = sub == "cur"
        return entries

    def refresh(self) -> None:
        """Synchronize UID map and sequence cache with disk (never marks Git dirty)."""
        scanned = self._scan_maildir()
        before_uids = dict(self.uids)
        before_next = self.next_uid

        removed_bases = [base for base in before_uids if base not in scanned]
        added_bases = [base for base in sorted(scanned.keys()) if base not in before_uids]

        self.uids = {base: uid for base, uid in self.uids.items() if base in scanned}
        for base in added_bases:
            self.uids[base] = self.next_uid
            self.next_uid += 1

        ordered = sorted(scanned.keys(), key=lambda base: self.uids[base])
        self._entries = [
            (seq, self.uids[base], scanned[base])
            for seq, base in enumerate(ordered, start=1)
        ]

        if self.uids != before_uids or self.next_uid != before_next:
            self._save_uidmap()

        if not self._initialized:
            self._initialized = True
            logger.info(
                "Maildir scanned %s: messages=%d unseen=%d uidvalidity=%d uidnext=%d",
                self.path,
                len(self._entries),
                self.getUnseenCount(),
                self.uidvalidity,
                self.next_uid,
            )
        elif added_bases or removed_bases:
            logger.info(
                "Maildir refresh %s: +%d added, -%d removed (messages=%d unseen=%d)",
                self.path,
                len(added_bases),
                len(removed_bases),
                len(self._entries),
                self.getUnseenCount(),
            )
            for base in added_bases:
                logger.debug("Maildir discovered message %s (uid=%d)", base, self.uids[base])
            for base in removed_bases:
                logger.debug("Maildir removed missing message %s", base)
        else:
            logger.debug(
                "Maildir refresh %s: unchanged (messages=%d unseen=%d)",
                self.path,
                len(self._entries),
                self.getUnseenCount(),
            )

    def getFlags(self) -> list[str]:
        return list(MAILBOX_FLAGS)

    def getHierarchicalDelimiter(self) -> str:
        return "/"

    def getUIDValidity(self) -> int:
        return self.uidvalidity

    def getUIDNext(self) -> int:
        return self.next_uid

    def getUID(self, message: int) -> int:
        idx = int(message) - 1
        if idx < 0 or idx >= len(self._entries):
            return 0
        return self._entries[idx][1]

    def getMessageCount(self) -> int:
        return len(self._entries)

    def getRecentCount(self) -> int:
        return 0

    def getUnseenCount(self) -> int:
        return sum(1 for _, _, entry in self._entries if "S" not in entry.flags)

    def getFirstUnseen(self) -> int:
        for seq, _, entry in self._entries:
            if "S" not in entry.flags:
                return seq
        return 0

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
    ) -> list[tuple[int, int, _DiskEntry]]:
        if not self._entries:
            return []
        last_val = self._entries[-1][1] if uid else len(self._entries)
        try:
            messages.last = last_val
        except ValueError:
            pass

        selected: list[tuple[int, int, _DiskEntry]] = []
        for seq, uid_val, entry in self._entries:
            target = uid_val if uid else seq
            if target in messages:
                selected.append((seq, uid_val, entry))
        return selected

    def fetch(
        self, messages: imap4.MessageSet, uid: int = 0
    ) -> list[tuple[int, BaseIMAPMessage]]:
        result: list[tuple[int, BaseIMAPMessage]] = []
        for seq, uid_val, entry in self._selected(messages, bool(uid)):
            raw = entry.path.read_bytes()
            mtime = entry.path.stat().st_mtime
            result.append(
                (
                    seq,
                    BaseIMAPMessage(
                        uid=uid_val,
                        raw=raw,
                        flags=entry.flags,
                        internal_date=mtime,
                    ),
                )
            )
        return result

    def store(
        self,
        messages: imap4.MessageSet,
        flags: Iterable[str | bytes],
        mode: int,
        uid: int = 0,
    ) -> dict[int, list[str]]:
        target_letters = flags_to_letters(flags)
        cur_dir = self.path / "cur"
        cur_dir.mkdir(parents=True, exist_ok=True)
        updated: dict[int, list[str]] = {}
        mutated = False
        changed = 0

        for seq, uid_val, entry in self._selected(messages, bool(uid)):
            current = set(entry.flags)
            if mode == 0:
                new_letters = set(target_letters)
            elif mode > 0:
                new_letters = current | target_letters
            else:
                new_letters = current - target_letters
            new_str = letters_to_str(new_letters)
            dest = cur_dir / f"{entry.base}:2,{new_str}"

            entry_changed = False
            if entry.path != dest:
                logger.debug(
                    "Maildir store move %s -> %s (uid=%d)",
                    entry.path.name,
                    dest.name,
                    uid_val,
                )
                os.replace(entry.path, dest)
                mutated = True
                entry_changed = True

            for dup in list(entry.all_paths):
                if dup != dest and dup.exists():
                    dup.unlink()
                    mutated = True
                    entry_changed = True

            if entry_changed:
                changed += 1

            entry.path = dest
            entry.flags = new_str
            entry.in_cur = True
            entry.all_paths = [dest]
            updated[seq] = letters_to_imap(new_str)

        mode_str = "set" if mode == 0 else ("+add" if mode > 0 else "-remove")
        if mutated:
            logger.info(
                "Maildir store %s: updated %d message(s) (mode=%s flags=%s)",
                self.path,
                changed,
                mode_str,
                letters_to_imap(letters_to_str(target_letters)),
            )
            if self.on_mutate is not None:
                self.on_mutate("store")
        else:
            logger.debug(
                "Maildir store %s: no changes (%d matched)",
                self.path,
                len(updated),
            )
        return updated

    def expunge(self) -> list[int]:
        to_delete = [
            (seq, entry)
            for seq, _uid_val, entry in reversed(self._entries)
            if "T" in entry.flags
        ]
        if not to_delete:
            logger.debug("Maildir expunge %s: nothing to expunge", self.path)
            return []

        deleted_seqs: list[int] = []
        for seq, entry in to_delete:
            for path in entry.all_paths:
                if path.exists():
                    path.unlink()
            deleted_seqs.append(seq)

        self.refresh()
        logger.info(
            "Maildir expunge %s: deleted %d message(s) (seqs=%s)",
            self.path,
            len(deleted_seqs),
            deleted_seqs,
        )
        if self.on_mutate is not None:
            self.on_mutate("expunge")
        return deleted_seqs

    def _find_base_files(self, base: str) -> list[Path]:
        matches: list[Path] = []
        for sub in ("new", "cur"):
            subdir = self.path / sub
            if not subdir.is_dir():
                continue
            for name in sorted(os.listdir(subdir)):
                if name.startswith("."):
                    continue
                if name == base or name.startswith(f"{base}:2,"):
                    p = subdir / name
                    if p.is_file():
                        matches.append(p)
        return matches

    def addMessage(
        self,
        message: Any,
        flags: Iterable[str | bytes] = (),
        date: Any = None,
    ) -> defer.Deferred[int]:
        raw = _read_raw_bytes(message)
        key = self.md.add(raw)
        flag_str = letters_to_str(flags_to_letters(flags))

        cur_dir = self.path / "cur"
        cur_dir.mkdir(parents=True, exist_ok=True)
        dest = cur_dir / f"{key}:2,{flag_str}"

        candidates = self._find_base_files(key)
        if not candidates:
            raise RuntimeError(f"Maildir.add did not create message file for key {key}")
        source = candidates[-1]
        if source != dest:
            os.replace(source, dest)
        for dup in candidates:
            if dup != dest and dup.exists():
                dup.unlink()

        if date is not None:
            ts = parse_imap_date(date)
            os.utime(dest, (ts, ts))

        self.refresh()
        uid = self.uids[key]
        logger.info(
            "Maildir append %s: uid=%d key=%s flags=%s bytes=%d",
            self.path,
            uid,
            key,
            letters_to_imap(flag_str),
            len(raw),
        )
        if self.on_mutate is not None:
            self.on_mutate("append")
        return defer.succeed(uid)

    def prune_seen(self, retention_days: int) -> int:
        if retention_days <= 0:
            return 0
        self.refresh()
        cutoff = time.time() - (retention_days * 86400)
        removed = 0
        for _seq, _uid_val, entry in self._entries:
            if "S" not in entry.flags:
                continue
            try:
                mtime = entry.path.stat().st_mtime
            except FileNotFoundError:
                continue
            if mtime < cutoff:
                for p in entry.all_paths:
                    if p.exists():
                        p.unlink()
                removed += 1

        if removed > 0:
            self.refresh()
            logger.info(
                "Maildir prune %s: removed %d seen message(s) older than %dd (remaining=%d)",
                self.path,
                removed,
                retention_days,
                len(self._entries),
            )
            if self.on_mutate is not None:
                self.on_mutate("prune")
        else:
            logger.debug(
                "Maildir prune %s: 0 seen messages older than %dd",
                self.path,
                retention_days,
            )
        return removed

    def destroy(self) -> None:
        self.md.close()
