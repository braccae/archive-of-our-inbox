"""Convert an AO3 works search URL into a feed + filter TOML configuration."""

from __future__ import annotations

import re
from urllib.parse import parse_qs, quote, urlparse

_NUMERIC_ID_PARAMS = frozenset(
    {
        "rating_ids",
        "warning_ids",
        "archive_warning_ids",
        "category_ids",
        "fandom_ids",
        "character_ids",
        "relationship_ids",
        "freeform_ids",
    }
)


def _first(params: dict[str, list[str]], *keys: str) -> str | None:
    for key in keys:
        vals = params.get(key)
        if vals:
            cleaned = vals[0].strip()
            if cleaned:
                return cleaned
    return None


def _all(params: dict[str, list[str]], *keys: str) -> list[str]:
    out: list[str] = []
    for key in keys:
        for val in params.get(key, []):
            for item in val.split(","):
                cleaned = item.strip()
                if cleaned and cleaned not in out:
                    out.append(cleaned)
    return out


def _toml_str(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace('"', '\\"')
    return f'"{escaped}"'


def _toml_list(values: list[str]) -> str:
    return "[" + ", ".join(_toml_str(v) for v in values) + "]"


def _map_bool_param(val: str | None) -> str | None:
    if val is None:
        return None
    norm = val.strip().lower()
    if norm in ("t", "true", "1", "yes"):
        return "true"
    if norm in ("f", "false", "0", "no"):
        return "false"
    return None


def ao3_encode_tag(tag: str) -> str:
    """Encode an AO3 tag name for use in ``/tags/<tag>/works`` URLs."""
    mapped = (
        tag.strip()
        .replace("/", "*s*")
        .replace("&", "*a*")
        .replace(".", "*d*")
        .replace("#", "*h*")
        .replace("?", "*q*")
    )
    return quote(mapped, safe="*-_~()")


def _slug_name(tag_id: str) -> str:
    slug = re.sub(r"[^a-zA-Z0-9]+", "-", tag_id.strip().lower()).strip("-")
    return slug or "ao3-feed"


def search_url_to_toml(
    search_url: str,
    *,
    feed_url: str | None = None,
    name: str | None = None,
) -> tuple[str, list[str]]:
    """Convert an AO3 ``/works`` search URL into TOML text and a list of warnings."""
    parsed = urlparse(search_url.strip())
    if not parsed.scheme or not parsed.netloc:
        raise ValueError(f"Invalid search URL: {search_url!r}")

    params = parse_qs(parsed.query, keep_blank_values=False)
    warnings: list[str] = []

    tag_id = _first(params, "tag_id")
    if feed_url:
        resolved_feed_url = feed_url.strip()
    elif tag_id:
        resolved_feed_url = f"https://archiveofourown.org/tags/{ao3_encode_tag(tag_id)}/works"
    else:
        raise ValueError("AO3 search URL does not specify tag_id; provide --feed-url")

    feed_name = name.strip() if name and name.strip() else (tag_id or "AO3 Feed")

    query_text = _first(params, "work_search[query]", "query")
    if query_text:
        warnings.append(
            f"Unsupported free-text search query ignored (work_search[query]={query_text!r})"
        )

    for key in sorted(params.keys()):
        bare = key
        if key.startswith("work_search[") and key.endswith("]"):
            bare = key[len("work_search[") : -1]
        if bare.rstrip("[]") in _NUMERIC_ID_PARAMS:
            warnings.append(
                f"Numeric AO3 filter parameter {key!r} cannot be mapped automatically to tag names"
            )

    required_tags = _all(params, "work_search[other_tag_names]", "other_tag_names")
    excluded_tags = _all(params, "work_search[excluded_tag_names]", "excluded_tag_names")
    languages = _all(params, "work_search[language_id]", "language_id")

    words_min_raw = _first(params, "work_search[words_from]", "words_from")
    words_max_raw = _first(params, "work_search[words_to]", "words_to")
    complete = _map_bool_param(_first(params, "work_search[complete]", "complete"))
    crossover = _map_bool_param(_first(params, "work_search[crossover]", "crossover"))
    date_from = _first(params, "work_search[date_from]", "date_from")
    date_to = _first(params, "work_search[date_to]", "date_to")

    lines = [
        f"# Generated for {_slug_name(feed_name)}",
        "[feed]",
        f"name = {_toml_str(feed_name)}",
        f"url = {_toml_str(resolved_feed_url)}",
        "enabled = true",
        "poll_interval = 900",
        "backfill_pages = 0",
        "",
        "[filters]",
    ]

    if required_tags:
        lines.append(f"required_tags = {_toml_list(required_tags)}")
    if excluded_tags:
        lines.append(f"excluded_tags = {_toml_list(excluded_tags)}")
    if languages:
        lines.append(f"languages = {_toml_list(languages)}")
    if words_min_raw and words_min_raw.isdigit():
        lines.append(f"words_min = {int(words_min_raw)}")
    if words_max_raw and words_max_raw.isdigit():
        lines.append(f"words_max = {int(words_max_raw)}")
    if complete is not None:
        lines.append(f"complete = {_toml_str(complete)}")
    if crossover is not None:
        lines.append(f"crossover = {_toml_str(crossover)}")
    if date_from:
        lines.append(f"updated_since = {_toml_str(date_from)}")
    if date_to:
        lines.append(f"updated_until = {_toml_str(date_to)}")

    return "\n".join(lines) + "\n", warnings
