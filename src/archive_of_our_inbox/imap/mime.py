"""Shared MIME message/subpart wrappers and RFC 5322/3501 parsing helpers."""

from __future__ import annotations

import datetime
import email
import email.header
import email.message
import email.utils
import io
import re
import time

from twisted.mail import imap4
from zope.interface import implementer

from archive_of_our_inbox.imap.flags import letters_to_imap

_IMAP_DATE_RE = re.compile(
    r'^\s*"?(\d{1,2})-([A-Za-z]{3})-(\d{4})\s+(\d{2}):(\d{2}):(\d{2})\s+([+-]\d{4})"?\s*$'
)
_MONTHS = {
    "jan": 1,
    "feb": 2,
    "mar": 3,
    "apr": 4,
    "may": 5,
    "jun": 6,
    "jul": 7,
    "aug": 8,
    "sep": 9,
    "oct": 10,
    "nov": 11,
    "dec": 12,
}


def sanitize_header_value(value: str) -> str:
    """Strip CR/LF/NUL and control characters from an email header value."""
    out: list[str] = []
    for ch in value:
        code = ord(ch)
        if ch in ("\r", "\n", "\x00"):
            continue
        if ch == "\t":
            out.append(" ")
            continue
        if code < 0x20 or code == 0x7F:
            continue
        out.append(ch)
    return "".join(out).strip()


def parse_imap_date(date: str | bytes | int | float | None) -> float:
    """Parse an IMAP date-time, RFC 2822 date, or numeric timestamp into UTC epoch seconds."""
    if date is None:
        return time.time()
    if isinstance(date, (int, float)):
        return float(date)
    if isinstance(date, bytes):
        text = date.decode("latin-1", errors="replace").strip()
    else:
        text = str(date).strip()

    if not text:
        return time.time()

    try:
        return float(text)
    except ValueError:
        pass

    match = _IMAP_DATE_RE.match(text)
    if match:
        day, mon_str, year, hour, minute, second, offset = match.groups()
        month = _MONTHS.get(mon_str.lower())
        if month is not None:
            sign = 1 if offset[0] == "+" else -1
            tz_hours = int(offset[1:3])
            tz_mins = int(offset[3:5])
            tz = datetime.timezone(
                datetime.timedelta(hours=sign * tz_hours, minutes=sign * tz_mins)
            )
            dt = datetime.datetime(
                int(year),
                month,
                int(day),
                int(hour),
                int(minute),
                int(second),
                tzinfo=tz,
            )
            return dt.timestamp()

    ttup = email.utils.parsedate_tz(text)
    if ttup is not None:
        return float(email.utils.mktime_tz(ttup))

    return time.time()


def _ascii_header_value(value: object) -> str:
    """Convert a header value to ASCII-safe ``str`` for Twisted ``_formatHeaders``."""
    text = str(value)
    try:
        text.encode("ascii")
        return text
    except UnicodeEncodeError:
        return email.header.Header(text, "utf-8").encode()


def extract_headers(
    message: email.message.Message, negate: bool, *names: str | bytes
) -> dict[str, str]:
    """Return headers matching (or excluding when ``negate=True``) ``names``."""
    wanted = {
        (n.decode("latin-1") if isinstance(n, bytes) else str(n)).strip().lower()
        for n in names
    }
    result: dict[str, str] = {}
    for key, val in message.items():
        key_str = str(key)
        match = key_str.lower() in wanted
        if (not match) if negate else match:
            result[key_str] = _ascii_header_value(val)
    return result


def split_raw_body(raw: bytes) -> bytes:
    """Extract the raw body bytes after the earliest header/body separator."""
    candidates: list[tuple[int, int]] = []
    for sep in (b"\r\n\r\n", b"\n\n"):
        idx = raw.find(sep)
        if idx != -1:
            candidates.append((idx, len(sep)))
    if not candidates:
        return b""
    idx, sep_len = min(candidates, key=lambda pair: pair[0])
    return raw[idx + sep_len :]


@implementer(imap4.IMessagePart)
class MimeSubPart:
    """Twisted ``IMessagePart`` adapter wrapping an :class:`email.message.Message` part."""

    def __init__(self, message: email.message.Message) -> None:
        self.message = message
        self._cached_body: bytes | None = None

    def getHeaders(self, negate: bool, *names: str | bytes) -> dict[str, str]:
        return extract_headers(self.message, negate, *names)

    def _body_bytes(self) -> bytes:
        if self._cached_body is None:
            self._cached_body = split_raw_body(self.message.as_bytes())
        return self._cached_body

    def getBodyFile(self) -> io.BytesIO:
        return io.BytesIO(self._body_bytes())

    def getSize(self) -> int:
        return len(self._body_bytes())

    def isMultipart(self) -> bool:
        return self.message.is_multipart()

    def getSubPart(self, part: int) -> MimeSubPart:
        payload = self.message.get_payload()
        if not isinstance(payload, list) or part < 0 or part >= len(payload):
            raise IndexError(f"Subpart index out of range: {part}")
        return MimeSubPart(payload[part])


@implementer(imap4.IMessage, imap4.IMessageFile)
class BaseIMAPMessage:
    """Shared Twisted ``IMessage`` and ``IMessageFile`` implementation."""

    def __init__(
        self,
        uid: int,
        raw: bytes,
        flags: str,
        internal_date: float,
        recent: bool = False,
    ) -> None:
        self.uid = uid
        self.raw = raw
        self.flags = flags
        self.internal_date = float(internal_date)
        self.recent = recent
        self._message: email.message.Message | None = None

    @property
    def message(self) -> email.message.Message:
        if self._message is None:
            self._message = email.message_from_bytes(self.raw)
        return self._message

    def open(self) -> io.BytesIO:
        return io.BytesIO(self.raw)

    def getUID(self) -> int:
        return self.uid

    def getFlags(self) -> list[str]:
        return letters_to_imap(self.flags, recent=self.recent)

    def getInternalDate(self) -> str:
        # Must return str: Twisted search_ON / search_SINCE pass this to email.utils.parsedate().
        return email.utils.formatdate(self.internal_date, localtime=True)

    def getHeaders(self, negate: bool, *names: str | bytes) -> dict[str, str]:
        return extract_headers(self.message, negate, *names)

    def getBodyFile(self) -> io.BytesIO:
        return io.BytesIO(split_raw_body(self.raw))

    def getSize(self) -> int:
        return len(self.raw)

    def isMultipart(self) -> bool:
        return self.message.is_multipart()

    def getSubPart(self, part: int) -> MimeSubPart:
        payload = self.message.get_payload()
        if not isinstance(payload, list) or part < 0 or part >= len(payload):
            raise IndexError(f"Subpart index out of range: {part}")
        return MimeSubPart(payload[part])
