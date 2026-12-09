"""AO3 HTML works-listing parser into :class:`Entry` items."""

from __future__ import annotations

import datetime
import html
import re
from html.parser import HTMLParser

from archive_of_our_inbox.poller.atom import (
    Entry,
    ParseError,
    _date_prefix,
    _dedupe_tags,
    _parse_int,
)

_WORK_ID_ATTR_RE = re.compile(r"^work_(\d+)$")
_WORK_HREF_RE = re.compile(r"/works/(\d+)(?:[/?#]|$)")
_UPDATED_AT_RE = re.compile(r"\bupdated_at\s*=\s*(\d+)\b")
_CHAPTERS_RE = re.compile(r"(\d[\d,]*)\s*/\s*(\d[\d,]*|\?)")
_AO3_ERROR_TITLE_RE = re.compile(
    r"(?:^|\b)(?:404\s+Error|50[023]\b|429\b|Retry\s+later|Maintenance)\b",
    re.IGNORECASE,
)
_AO3_MAIN_CLASSES = (
    "works-index",
    "works-search",
    "tags-",
    "users-",
    "collections-",
)


def _class_tokens(attrs_dict: dict[str, str | None]) -> set[str]:
    raw = attrs_dict.get("class") or ""
    return {tok.strip().lower() for tok in raw.split() if tok.strip()}


def _parse_ao3_datetime(raw: str) -> str | None:
    cleaned = " ".join(raw.split()).strip()
    if not cleaned:
        return None
    for fmt in ("%d %b %Y", "%d %B %Y", "%Y-%m-%d"):
        try:
            return datetime.datetime.strptime(cleaned, fmt).date().isoformat()
        except ValueError:
            continue
    return _date_prefix(cleaned)


def _epoch_to_iso(epoch_str: str) -> str:
    try:
        ts = int(epoch_str)
    except ValueError:
        return ""
    return datetime.datetime.fromtimestamp(ts, tz=datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )


class _WorkBlurb:
    """Mutable accumulator for a single AO3 ``<li id="work_...">`` blurb."""

    def __init__(self, work_id: str) -> None:
        self.work_id = work_id
        self.title = ""
        self.authors: list[str] = []
        self.h4_non_title_parts: list[str] = []
        self.updated = ""
        self.updated_date: str | None = None
        self.fandoms: list[str] = []
        self.rating = ""
        self.req_warnings: list[str] = []
        self.categories: list[str] = []
        self.complete_badge: bool | None = None
        self.tag_warnings: list[str] = []
        self.relationships: list[str] = []
        self.characters: list[str] = []
        self.additional_tags: list[str] = []
        self.summary_parts: list[str] = []
        self.has_stats = False
        self.language = ""
        self.language_code = ""
        self.words: int | None = None
        self.chapters_done: int | None = None
        self.chapters_total: int | None = None
        self.complete: bool | None = None
        self.kudos: int | None = None
        self.bookmarks: int | None = None
        self.hits: int | None = None

    def to_entry(self) -> Entry | None:
        if not self.work_id:
            return None

        author = ", ".join(dict.fromkeys(a for a in self.authors if a))
        if not author:
            other_text = " ".join(self.h4_non_title_parts)
            if re.search(r"\banonymous\b", other_text, re.IGNORECASE):
                author = "Anonymous"

        updated = self.updated
        updated_date = self.updated_date or (_date_prefix(updated) if updated else None)
        if not updated and updated_date:
            updated = f"{updated_date}T00:00:00Z"

        warnings_list = self.tag_warnings if self.tag_warnings else self.req_warnings
        fandoms = tuple(dict.fromkeys(self.fandoms))
        relationships = tuple(dict.fromkeys(self.relationships))
        characters = tuple(dict.fromkeys(self.characters))
        additional_tags = tuple(dict.fromkeys(self.additional_tags))
        warnings = tuple(dict.fromkeys(warnings_list))
        categories = tuple(dict.fromkeys(self.categories))

        complete = self.complete if self.complete is not None else self.complete_badge
        kudos = 0 if (self.has_stats and self.kudos is None) else self.kudos
        bookmarks = 0 if (self.has_stats and self.bookmarks is None) else self.bookmarks

        rating_tuple = (self.rating,) if self.rating else ()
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

        summary_html = "".join(self.summary_parts).strip()
        title = self.title.strip() or "Untitled Work"

        return Entry(
            work_id=self.work_id,
            url=f"https://archiveofourown.org/works/{self.work_id}",
            title=title,
            author=author,
            published="",
            updated=updated,
            summary_html=summary_html,
            words=self.words,
            chapters_done=self.chapters_done,
            chapters_total=self.chapters_total,
            complete=complete,
            crossover=len(fandoms) > 1,
            language=self.language,
            fandoms=fandoms,
            relationships=relationships,
            additional_tags=additional_tags,
            warnings=warnings,
            rating=self.rating,
            kudos=kudos,
            bookmarks=bookmarks,
            hits=self.hits,
            published_date=None,
            updated_date=updated_date,
            all_tags=all_tags,
            characters=characters,
            categories=categories,
            language_code=self.language_code,
        )


class _AO3WorksHTMLParser(HTMLParser):
    """Streaming HTML parser for AO3 work index/search listings."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.entries: list[Entry] = []
        self.title_parts: list[str] = []
        self.in_page_title = False
        self.has_works_marker = False
        self.body_text_parts: list[str] = []

        self._blurb: _WorkBlurb | None = None
        self._li_depth = 0

        self._in_h4 = False
        self._h4_title_link = False
        self._h4_author_link = False
        self._h4_link_parts: list[str] = []

        self._in_fandoms = False
        self._in_fandom_tag = False
        self._fandom_parts: list[str] = []

        self._in_required_tags = False
        self._in_datetime = False
        self._datetime_parts: list[str] = []

        self._in_tags_commas = False
        self._current_tag_group: str | None = None
        self._in_comma_tag = False
        self._comma_tag_parts: list[str] = []

        self._summary_depth = 0

        self._in_stats = False
        self._current_dd_class: str | None = None
        self._dd_parts: list[str] = []

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        tag_l = tag.lower()
        attr_map = dict(attrs)
        classes = _class_tokens(attr_map)

        if self._blurb is not None and self._summary_depth > 0:
            if tag_l == "blockquote":
                self._summary_depth += 1
            elif tag_l == "br":
                self._blurb.summary_parts.append("\n")
            elif tag_l in ("p", "div", "li"):
                self._blurb.summary_parts.append("<" + tag_l + ">")
            return

        if tag_l == "title" and self._blurb is None:
            self.in_page_title = True
            return

        if tag_l == "div" and (attr_map.get("id") or "").lower() == "main":
            if any(
                cls == marker or (marker.endswith("-") and cls.startswith(marker))
                for cls in classes
                for marker in _AO3_MAIN_CLASSES
            ):
                self.has_works_marker = True

        if tag_l == "ol" and {"work", "index"}.issubset(classes):
            self.has_works_marker = True

        if tag_l == "li":
            if self._blurb is None:
                raw_id = (attr_map.get("id") or "").strip()
                match = _WORK_ID_ATTR_RE.match(raw_id)
                if match or ({"work", "blurb"}.issubset(classes)):
                    work_id = match.group(1) if match else ""
                    self._blurb = _WorkBlurb(work_id)
                    self._li_depth = 1
                    return
            else:
                self._li_depth += 1
                if self._in_tags_commas:
                    for group in ("warnings", "relationships", "characters", "freeforms"):
                        if group in classes:
                            self._current_tag_group = group
                            break
                return

        if self._blurb is None:
            return

        if tag_l == "h4" and "heading" in classes:
            self._in_h4 = True
            return

        if self._in_h4 and tag_l == "a":
            href = (attr_map.get("href") or "").strip()
            rel = {r.strip().lower() for r in (attr_map.get("rel") or "").split() if r.strip()}
            if "author" in rel:
                self._h4_author_link = True
                self._h4_link_parts = []
            elif not self._blurb.title and (match := _WORK_HREF_RE.search(href)):
                if not self._blurb.work_id:
                    self._blurb.work_id = match.group(1)
                self._h4_title_link = True
                self._h4_link_parts = []
            return

        if tag_l == "h5" and {"fandoms", "heading"}.issubset(classes):
            self._in_fandoms = True
            return

        if self._in_fandoms and tag_l == "a" and "tag" in classes:
            self._in_fandom_tag = True
            self._fandom_parts = []
            return

        if tag_l == "ul" and "required-tags" in classes:
            self._in_required_tags = True
            return

        if self._in_required_tags and tag_l == "span":
            title_val = (attr_map.get("title") or "").strip()
            if "rating" in classes and title_val:
                self._blurb.rating = title_val
            elif "warnings" in classes and title_val:
                self._blurb.req_warnings.extend(
                    part.strip() for part in title_val.split(",") if part.strip()
                )
            elif "category" in classes and title_val:
                for part in title_val.split(","):
                    cleaned = part.strip()
                    if cleaned and cleaned.lower() != "no category":
                        self._blurb.categories.append(cleaned)
            elif "complete-yes" in classes:
                self._blurb.complete_badge = True
            elif "complete-no" in classes:
                self._blurb.complete_badge = False
            return

        if tag_l == "p" and "datetime" in classes:
            self._in_datetime = True
            self._datetime_parts = []
            return

        if tag_l == "ul" and "tags" in classes and "commas" in classes:
            self._in_tags_commas = True
            return

        if self._in_tags_commas and self._current_tag_group and tag_l == "a" and "tag" in classes:
            self._in_comma_tag = True
            self._comma_tag_parts = []
            return

        if tag_l == "blockquote" and "summary" in classes:
            self._summary_depth = 1
            return

        if tag_l == "dl" and "stats" in classes:
            self._in_stats = True
            self._blurb.has_stats = True
            return

        if self._in_stats and tag_l == "dd":
            for stat_cls in ("language", "words", "chapters", "kudos", "bookmarks", "hits"):
                if stat_cls in classes:
                    self._current_dd_class = stat_cls
                    self._dd_parts = []
                    if stat_cls == "language":
                        lang_attr = (attr_map.get("lang") or "").strip()
                        if lang_attr:
                            self._blurb.language_code = lang_attr
                    break

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        del attrs
        if self._blurb is not None and self._summary_depth > 0 and tag.lower() == "br":
            self._blurb.summary_parts.append("\n")

    def handle_endtag(self, tag: str) -> None:
        tag_l = tag.lower()

        if tag_l == "title" and self.in_page_title:
            self.in_page_title = False
            return

        if self._blurb is None:
            return

        if self._summary_depth > 0:
            if tag_l == "blockquote":
                self._summary_depth -= 1
            elif tag_l in ("p", "div", "li"):
                self._blurb.summary_parts.append("</" + tag_l + ">")
            return

        if tag_l == "li":
            if self._in_tags_commas and self._li_depth == 2:
                self._current_tag_group = None
            self._li_depth -= 1
            if self._li_depth <= 0:
                entry = self._blurb.to_entry()
                if entry is not None:
                    self.entries.append(entry)
                self._blurb = None
                self._li_depth = 0
                self._in_h4 = False
                self._in_fandoms = False
                self._in_required_tags = False
                self._in_datetime = False
                self._in_tags_commas = False
                self._current_tag_group = None
                self._in_stats = False
                self._current_dd_class = None
            return

        if tag_l == "a":
            if self._h4_title_link:
                self._blurb.title = " ".join("".join(self._h4_link_parts).split()).strip()
                self._h4_title_link = False
                self._h4_link_parts = []
            elif self._h4_author_link:
                author = " ".join("".join(self._h4_link_parts).split()).strip()
                if author:
                    self._blurb.authors.append(author)
                self._h4_author_link = False
                self._h4_link_parts = []
            elif self._in_fandom_tag:
                fandom = " ".join("".join(self._fandom_parts).split()).strip()
                if fandom:
                    self._blurb.fandoms.append(fandom)
                self._in_fandom_tag = False
                self._fandom_parts = []
            elif self._in_comma_tag:
                tag_text = " ".join("".join(self._comma_tag_parts).split()).strip()
                if tag_text:
                    if self._current_tag_group == "warnings":
                        self._blurb.tag_warnings.append(tag_text)
                    elif self._current_tag_group == "relationships":
                        self._blurb.relationships.append(tag_text)
                    elif self._current_tag_group == "characters":
                        self._blurb.characters.append(tag_text)
                    elif self._current_tag_group == "freeforms":
                        self._blurb.additional_tags.append(tag_text)
                self._in_comma_tag = False
                self._comma_tag_parts = []
            return

        if tag_l == "h4" and self._in_h4:
            self._in_h4 = False
            return

        if tag_l == "h5" and self._in_fandoms:
            self._in_fandoms = False
            return

        if tag_l == "ul":
            if self._in_required_tags:
                self._in_required_tags = False
            elif self._in_tags_commas:
                self._in_tags_commas = False
                self._current_tag_group = None
            return

        if tag_l == "p" and self._in_datetime:
            self._blurb.updated_date = _parse_ao3_datetime("".join(self._datetime_parts))
            self._in_datetime = False
            self._datetime_parts = []
            return

        if tag_l == "dd" and self._current_dd_class is not None:
            raw_val = " ".join("".join(self._dd_parts).split()).strip()
            cls_name = self._current_dd_class
            if cls_name == "language":
                self._blurb.language = raw_val
            elif cls_name == "words":
                self._blurb.words = 0 if not raw_val else _parse_int(raw_val)
            elif cls_name == "chapters":
                if match := _CHAPTERS_RE.search(raw_val):
                    done = _parse_int(match.group(1))
                    total_raw = match.group(2)
                    self._blurb.chapters_done = done
                    if total_raw == "?":
                        self._blurb.chapters_total = None
                        self._blurb.complete = False
                    else:
                        total = _parse_int(total_raw)
                        self._blurb.chapters_total = total
                        if done is not None and total is not None:
                            self._blurb.complete = done >= total
            elif cls_name == "kudos":
                self._blurb.kudos = _parse_int(raw_val)
            elif cls_name == "bookmarks":
                self._blurb.bookmarks = _parse_int(raw_val)
            elif cls_name == "hits":
                self._blurb.hits = _parse_int(raw_val)
            self._current_dd_class = None
            self._dd_parts = []
            return

        if tag_l == "dl" and self._in_stats:
            self._in_stats = False
            self._current_dd_class = None

    def handle_data(self, data: str) -> None:
        if self.in_page_title:
            self.title_parts.append(data)
            return

        if self._blurb is None:
            if len(self.body_text_parts) < 32:
                stripped = data.strip()
                if stripped:
                    self.body_text_parts.append(stripped)
            return

        if self._summary_depth > 0:
            self._blurb.summary_parts.append(html.escape(data))
            return

        if self._h4_title_link or self._h4_author_link:
            self._h4_link_parts.append(data)
        elif self._in_h4:
            self._blurb.h4_non_title_parts.append(data)
        elif self._in_fandom_tag:
            self._fandom_parts.append(data)
        elif self._in_datetime:
            self._datetime_parts.append(data)
        elif self._in_comma_tag:
            self._comma_tag_parts.append(data)
        elif self._current_dd_class is not None:
            self._dd_parts.append(data)

    def handle_comment(self, data: str) -> None:
        if self._blurb is not None and not self._blurb.updated:
            if match := _UPDATED_AT_RE.search(data):
                self._blurb.updated = _epoch_to_iso(match.group(1))


def parse_html_works(body: str | bytes) -> list[Entry]:
    """Parse an AO3 HTML works listing page into a list of :class:`Entry` items."""
    text = body.decode("utf-8", errors="replace") if isinstance(body, bytes) else body
    if not text.strip():
        raise ParseError("Empty HTML response")

    parser = _AO3WorksHTMLParser()
    parser.feed(text)
    parser.close()

    if parser.entries:
        return parser.entries

    page_title = " ".join("".join(parser.title_parts).split()).strip()
    if page_title and _AO3_ERROR_TITLE_RE.search(page_title):
        raise ParseError(f"AO3 error HTML page: {page_title!r}")

    body_head = " ".join(parser.body_text_parts).strip().lower()
    if body_head == "retry later" or body_head.startswith("retry later "):
        raise ParseError("AO3 rate-limit HTML page: Retry later")

    if parser.has_works_marker or "archive of our own" in page_title.lower():
        return []

    raise ParseError("HTML response does not appear to be an AO3 works listing")
