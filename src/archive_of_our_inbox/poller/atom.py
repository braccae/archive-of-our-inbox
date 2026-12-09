"""Atom XML + AO3 HTML summary parser and filter evaluation."""

from __future__ import annotations

import html
import re
import xml.etree.ElementTree as ET
from collections.abc import Iterable
from dataclasses import dataclass
from html.parser import HTMLParser

from archive_of_our_inbox.poller.feeds import Filters

ATOM_NS = "http://www.w3.org/2005/Atom"
_WORK_URL_RE = re.compile(r"/works/(\d+)")
_WORK_ID_RE = re.compile(r"Work/(\d+)")
_DATE_PREFIX_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})")

LANG_NAMES: dict[str, str] = {
    "en": "english",
    "fr": "français",
    "es": "español",
    "de": "deutsch",
    "it": "italiano",
    "pt": "português",
    "ru": "русский",
    "ja": "日本語",
    "zh": "中文",
    "ko": "한국어",
}


class ParseError(ValueError):
    """Raised when an Atom feed XML document cannot be parsed."""


@dataclass(frozen=True)
class Entry:
    """Parsed AO3 Atom feed work entry."""

    work_id: str
    url: str
    title: str
    author: str
    published: str
    updated: str
    summary_html: str
    words: int | None
    chapters_done: int | None
    chapters_total: int | None
    complete: bool | None
    crossover: bool
    language: str
    fandoms: tuple[str, ...]
    relationships: tuple[str, ...]
    additional_tags: tuple[str, ...]
    warnings: tuple[str, ...]
    rating: str
    kudos: int | None
    bookmarks: int | None
    hits: int | None
    published_date: str | None
    updated_date: str | None
    all_tags: tuple[str, ...]
    characters: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    language_code: str = ""


class _SummaryTextExtractor(HTMLParser):
    """Convert AO3 summary HTML into clean newline-delimited logical lines."""

    _BLOCK_TAGS = frozenset({"p", "li", "div", "br", "tr", "dt", "dd"})

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self._parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        if tag.lower() in self._BLOCK_TAGS:
            self._parts.append("\n")

    def handle_data(self, data: str) -> None:
        self._parts.append(data)

    def lines(self) -> list[str]:
        raw = "".join(self._parts)
        return [re.sub(r"\s+", " ", line).strip() for line in raw.splitlines() if line.strip()]


def _parse_int(raw: str | None) -> int | None:
    if not raw:
        return None
    cleaned = raw.replace(",", "").strip()
    if not cleaned.isdigit():
        return None
    return int(cleaned)


def _split_tags(raw: str) -> tuple[str, ...]:
    items = [part.strip() for part in raw.split(",") if part.strip()]
    return tuple(items)


def _dedupe_tags(groups: Iterable[Iterable[str]]) -> tuple[str, ...]:
    seen: set[str] = set()
    ordered: list[str] = []
    for group in groups:
        for tag in group:
            norm = tag.strip().lower()
            if norm and norm not in seen:
                seen.add(norm)
                ordered.append(tag.strip())
    return tuple(ordered)


def parse_summary(summary_html: str) -> dict[str, object]:
    """Parse AO3 Atom ``<summary>`` HTML metadata lines."""
    extractor = _SummaryTextExtractor()
    extractor.feed(html.unescape(summary_html or ""))
    extractor.close()
    lines = extractor.lines()

    words: int | None = None
    chapters_done: int | None = None
    chapters_total: int | None = None
    complete: bool | None = None
    language = ""
    fandoms: tuple[str, ...] = ()
    relationships: tuple[str, ...] = ()
    characters: tuple[str, ...] = ()
    categories: tuple[str, ...] = ()
    additional_tags: tuple[str, ...] = ()
    warnings: tuple[str, ...] = ()
    rating = ""
    kudos: int | None = None
    bookmarks: int | None = None
    hits: int | None = None
    published_date: str | None = None
    updated_date: str | None = None

    for line in lines:
        if match := re.match(r"^Fandoms?:\s*(.+)$", line, flags=re.IGNORECASE):
            fandoms = _split_tags(match.group(1))
        elif match := re.match(r"^Relationships?:\s*(.+)$", line, flags=re.IGNORECASE):
            relationships = _split_tags(match.group(1))
        elif match := re.match(r"^Characters?:\s*(.+)$", line, flags=re.IGNORECASE):
            characters = _split_tags(match.group(1))
        elif match := re.match(r"^Categories?:\s*(.+)$", line, flags=re.IGNORECASE):
            categories = _split_tags(match.group(1))
        elif match := re.match(r"^Additional Tags?:\s*(.+)$", line, flags=re.IGNORECASE):
            additional_tags = _split_tags(match.group(1))
        elif match := re.match(
            r"^(?:Archive\s+)?Warnings?:\s*(.+)$", line, flags=re.IGNORECASE
        ):
            warnings = _split_tags(match.group(1))
        elif match := re.match(r"^Ratings?:\s*(.+)$", line, flags=re.IGNORECASE):
            rating = match.group(1).strip()

        if match := re.search(r"\bWords:\s*(\d+(?:,\d+)*)", line, flags=re.IGNORECASE):
            words = _parse_int(match.group(1))
        if match := re.search(
            r"\bChapters:\s*(\d+)\s*/\s*(\d+|\?)", line, flags=re.IGNORECASE
        ):
            chapters_done = int(match.group(1))
            total_raw = match.group(2)
            if total_raw == "?":
                chapters_total = None
                complete = False
            else:
                chapters_total = int(total_raw)
                complete = chapters_done >= chapters_total
        if match := re.search(r"\bLanguage:\s*([^\n,|]+)", line, flags=re.IGNORECASE):
            candidate = match.group(1).strip()
            # Stop if another labeled field appears on the same line (e.g. Words: ...).
            candidate = re.split(
                r"\s+(?:Words|Chapters|Stats|Published|Updated|Kudos|Bookmarks|Hits):",
                candidate,
                maxsplit=1,
                flags=re.IGNORECASE,
            )[0].strip()
            if candidate:
                language = candidate
        if match := re.search(
            r"\bPublished:\s*(\d{4}-\d{2}-\d{2})", line, flags=re.IGNORECASE
        ):
            published_date = match.group(1)
        if match := re.search(
            r"\bUpdated:\s*(\d{4}-\d{2}-\d{2})", line, flags=re.IGNORECASE
        ):
            updated_date = match.group(1)
        if match := re.search(r"\bKudos:\s*(\d+(?:,\d+)*)", line, flags=re.IGNORECASE):
            kudos = _parse_int(match.group(1))
        if match := re.search(r"\bBookmarks:\s*(\d+(?:,\d+)*)", line, flags=re.IGNORECASE):
            bookmarks = _parse_int(match.group(1))
        if match := re.search(r"\bHits:\s*(\d+(?:,\d+)*)", line, flags=re.IGNORECASE):
            hits = _parse_int(match.group(1))

    return {
        "words": words,
        "chapters_done": chapters_done,
        "chapters_total": chapters_total,
        "complete": complete,
        "crossover": len(fandoms) > 1,
        "language": language,
        "fandoms": fandoms,
        "relationships": relationships,
        "characters": characters,
        "categories": categories,
        "additional_tags": additional_tags,
        "warnings": warnings,
        "rating": rating,
        "kudos": kudos,
        "bookmarks": bookmarks,
        "hits": hits,
        "published_date": published_date,
        "updated_date": updated_date,
    }


def _date_prefix(iso_text: str) -> str | None:
    match = _DATE_PREFIX_RE.match(iso_text.strip())
    return match.group(1) if match else None


def detect_feed_format(body: str | bytes) -> str:
    """Return ``'html'`` for AO3 HTML pages or ``'atom'`` for Atom XML feeds."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    head = text.lstrip("\ufeff \t\r\n")[:1024].lower()
    if re.match(
        r"^(?:<!--.*?-->\s*)*(?:<!doctype\s+html|<html|<head|<body|<div|<ol|<title)\b",
        head,
        flags=re.DOTALL,
    ):
        return "html"
    if '<li id="work_' in head or "<li id='work_" in head:
        return "html"
    return "atom"


def parse_atom_feed(body: str | bytes) -> list[Entry]:
    """Parse an AO3 Atom feed XML document into a list of :class:`Entry` items."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    try:
        root = ET.fromstring(text)
    except ET.ParseError as exc:
        raise ParseError(f"Invalid Atom XML: {exc}") from exc

    if root.tag != f"{{{ATOM_NS}}}feed":
        raise ParseError(f"Unexpected Atom root element: {root.tag!r}")

    entries: list[Entry] = []
    for elem in root.findall(f"{{{ATOM_NS}}}entry"):
        title = (elem.findtext(f"{{{ATOM_NS}}}title") or "").strip() or "Untitled Work"
        published = (elem.findtext(f"{{{ATOM_NS}}}published") or "").strip()
        updated = (elem.findtext(f"{{{ATOM_NS}}}updated") or "").strip() or published
        author = (
            elem.findtext(f"{{{ATOM_NS}}}author/{{{ATOM_NS}}}name") or ""
        ).strip()
        summary_html = elem.findtext(f"{{{ATOM_NS}}}summary") or ""

        alt_url = ""
        for link in elem.findall(f"{{{ATOM_NS}}}link"):
            rel = (link.attrib.get("rel") or "alternate").lower()
            if rel == "alternate" and link.attrib.get("href"):
                alt_url = link.attrib["href"].strip()
                break

        raw_id = (elem.findtext(f"{{{ATOM_NS}}}id") or "").strip()
        work_id = ""
        if match := _WORK_URL_RE.search(alt_url):
            work_id = match.group(1)
        elif match := _WORK_ID_RE.search(raw_id):
            work_id = match.group(1)
        elif match := _WORK_URL_RE.search(raw_id):
            work_id = match.group(1)

        if not work_id:
            raise ParseError(f"Atom entry missing AO3 work_id (id={raw_id!r}, url={alt_url!r})")

        url = alt_url or f"https://archiveofourown.org/works/{work_id}"

        atom_categories = tuple(
            term.strip()
            for cat in elem.findall(f"{{{ATOM_NS}}}category")
            if (term := cat.attrib.get("term", "").strip())
        )

        meta = parse_summary(summary_html)
        fandoms = tuple(meta["fandoms"])  # type: ignore[arg-type]
        relationships = tuple(meta["relationships"])  # type: ignore[arg-type]
        characters = tuple(meta["characters"])  # type: ignore[arg-type]
        summary_categories = tuple(meta["categories"])  # type: ignore[arg-type]
        categories = _dedupe_tags((atom_categories, summary_categories))
        additional_tags = tuple(meta["additional_tags"])  # type: ignore[arg-type]
        warnings = tuple(meta["warnings"])  # type: ignore[arg-type]
        rating = str(meta["rating"])
        rating_tuple = (rating,) if rating else ()
        all_tags = _dedupe_tags(
            (
                categories,
                fandoms,
                relationships,
                characters,
                additional_tags,
                warnings,
                rating_tuple,
            )
        )

        published_date = meta["published_date"] or _date_prefix(published)
        updated_date = meta["updated_date"] or _date_prefix(updated)

        entries.append(
            Entry(
                work_id=work_id,
                url=url,
                title=title,
                author=author,
                published=published,
                updated=updated,
                summary_html=summary_html,
                words=meta["words"],  # type: ignore[arg-type]
                chapters_done=meta["chapters_done"],  # type: ignore[arg-type]
                chapters_total=meta["chapters_total"],  # type: ignore[arg-type]
                complete=meta["complete"],  # type: ignore[arg-type]
                crossover=bool(meta["crossover"]),
                language=str(meta["language"]),
                fandoms=fandoms,
                relationships=relationships,
                additional_tags=additional_tags,
                warnings=warnings,
                rating=rating,
                kudos=meta["kudos"],  # type: ignore[arg-type]
                bookmarks=meta["bookmarks"],  # type: ignore[arg-type]
                hits=meta["hits"],  # type: ignore[arg-type]
                published_date=published_date,  # type: ignore[arg-type]
                updated_date=updated_date,  # type: ignore[arg-type]
                all_tags=all_tags,
                characters=characters,
                categories=categories,
            )
        )

    return entries


def parse_feed(body: str | bytes) -> list[Entry]:
    """Parse an AO3 Atom XML feed or HTML works listing into :class:`Entry` items."""
    if detect_feed_format(body) == "html":
        from archive_of_our_inbox.poller.html_works import parse_html_works

        return parse_html_works(body)
    return parse_atom_feed(body)


def language_matches(
    entry_lang: str,
    wanted: Iterable[str],
    *,
    entry_lang_code: str = "",
) -> bool:
    """Return True if ``entry_lang`` or ``entry_lang_code`` matches any requested language."""
    wanted_list = [str(w).strip().lower() for w in wanted if str(w).strip()]
    if not wanted_list:
        return True

    norm_entry = (entry_lang or "").strip().lower()
    norm_code = (entry_lang_code or "").strip().lower()
    if not norm_entry and not norm_code:
        return False

    reverse_names = {name: code for code, name in LANG_NAMES.items()}

    for req in wanted_list:
        if norm_entry == req or (norm_code and norm_code == req):
            return True
        mapped = LANG_NAMES.get(req)
        if mapped is not None and norm_entry == mapped:
            return True
        rev_code = reverse_names.get(req)
        if rev_code is not None and (norm_entry == rev_code or (norm_code and norm_code == rev_code)):
            return True
        if norm_code:
            code_name = LANG_NAMES.get(norm_code)
            if code_name is not None and code_name == req:
                return True
    return False


def _matches_required(
    wanted: tuple[str, ...], actual: tuple[str, ...], match_mode: str
) -> bool:
    if not wanted:
        return True
    actual_norm = {item.strip().lower() for item in actual if item.strip()}
    wanted_norm = [item.strip().lower() for item in wanted if item.strip()]
    if match_mode == "any":
        return any(item in actual_norm for item in wanted_norm)
    return all(item in actual_norm for item in wanted_norm)


def _matches_excluded(excluded: tuple[str, ...], actual: tuple[str, ...]) -> bool:
    if not excluded:
        return False
    actual_norm = {item.strip().lower() for item in actual if item.strip()}
    return any(item.strip().lower() in actual_norm for item in excluded)


def filter_entry(entry: Entry, filters: Filters) -> tuple[bool, list[str]]:
    """Evaluate all filter constraints against ``entry`` and return failure reasons."""
    reasons: list[str] = []

    if not _matches_required(
        filters.required_relationships, entry.relationships, filters.required_match
    ):
        reasons.append("required_relationships")
    if _matches_excluded(filters.excluded_relationships, entry.relationships):
        reasons.append("excluded_relationships")
    if not _matches_required(filters.required_tags, entry.all_tags, filters.required_match):
        reasons.append("required_tags")
    if _matches_excluded(filters.excluded_tags, entry.all_tags):
        reasons.append("excluded_tags")
    if not language_matches(
        entry.language, filters.languages, entry_lang_code=entry.language_code
    ):
        reasons.append("languages")

    if filters.words_min is not None and filters.words_min > 0 and (
        entry.words is None or entry.words < filters.words_min
    ):
        reasons.append("words_min")
    if filters.words_max is not None and filters.words_max > 0 and (
        entry.words is None or entry.words > filters.words_max
    ):
        reasons.append("words_max")

    if filters.complete == "true" and entry.complete is not True:
        reasons.append("complete")
    elif filters.complete == "false" and entry.complete is not False:
        reasons.append("complete")

    if filters.crossover == "true" and not entry.crossover:
        reasons.append("crossover")
    elif filters.crossover == "false" and entry.crossover:
        reasons.append("crossover")

    if filters.min_kudos is not None and filters.min_kudos > 0 and (
        entry.kudos is None or entry.kudos < filters.min_kudos
    ):
        reasons.append("min_kudos")

    if filters.published_since is not None and (
        entry.published_date is None or entry.published_date < filters.published_since
    ):
        reasons.append("published_since")
    if filters.published_until is not None and (
        entry.published_date is None or entry.published_date > filters.published_until
    ):
        reasons.append("published_until")

    if filters.updated_since is not None and (
        entry.updated_date is None or entry.updated_date < filters.updated_since
    ):
        reasons.append("updated_since")
    if filters.updated_until is not None and (
        entry.updated_date is None or entry.updated_date > filters.updated_until
    ):
        reasons.append("updated_until")

    return (len(reasons) == 0, reasons)
