"""Case-insensitive IMAP flag normalization and canonical RFC 3501 output."""

from __future__ import annotations

from collections.abc import Iterable

FLAG_MAP_LOWER: dict[str, str] = {
    "\\seen": "S",
    "\\answered": "R",
    "\\flagged": "F",
    "\\deleted": "T",
    "\\draft": "D",
}

REV_FLAG_MAP: dict[str, str] = {
    "S": "\\Seen",
    "R": "\\Answered",
    "F": "\\Flagged",
    "T": "\\Deleted",
    "D": "\\Draft",
}

MAILBOX_FLAGS: list[str] = ["\\Seen", "\\Answered", "\\Flagged", "\\Deleted", "\\Draft"]


def flags_to_letters(flags: Iterable[str | bytes] | None) -> set[str]:
    """Convert IMAP flag names (case-insensitive) into Maildir flag letters."""
    if flags is None:
        return set()
    letters: set[str] = set()
    for raw in flags:
        if isinstance(raw, bytes):
            name = raw.decode("latin-1")
        else:
            name = str(raw)
        letter = FLAG_MAP_LOWER.get(name.strip().lower())
        if letter is not None:
            letters.add(letter)
    return letters


def letters_to_str(letters: Iterable[str]) -> str:
    """Return canonical sorted Maildir flag letters."""
    return "".join(sorted({ch for ch in letters if ch in REV_FLAG_MAP}))


def letters_to_imap(letters: Iterable[str], *, recent: bool = False) -> list[str]:
    """Return canonical RFC 3501 flag strings for a set/string of Maildir letters."""
    valid = sorted({ch for ch in letters if ch in REV_FLAG_MAP})
    result = [REV_FLAG_MAP[ch] for ch in valid]
    if recent:
        result.append("\\Recent")
    return result
