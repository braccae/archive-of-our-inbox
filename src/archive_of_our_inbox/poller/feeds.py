"""Feed TOML loader, filter schema validation, and SSRF URL validation."""

from __future__ import annotations

import datetime
import logging
import tomllib
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any
from urllib.parse import urlparse

logger = logging.getLogger(__name__)

_KNOWN_FEED_KEYS = frozenset(
    {
        "name",
        "url",
        "enabled",
        "poll_interval",
        "poll_interval_seconds",
        "backfill_pages",
    }
)

_KNOWN_FILTER_KEYS = frozenset(
    {
        "required_relationships",
        "excluded_relationships",
        "required_tags",
        "excluded_tags",
        "required_match",
        "languages",
        "words_min",
        "words_max",
        "complete",
        "crossover",
        "min_kudos",
        "published_since",
        "published_until",
        "updated_since",
        "updated_until",
    }
)


class ConfigError(ValueError):
    """Raised when a feed TOML file fails validation."""


def validate_feed_url(url: str, allowed_hosts: Iterable[str]) -> str:
    """Validate that a feed URL uses HTTPS, has no userinfo/non-443 port, and is allowlisted."""
    cleaned = url.strip()
    if not cleaned:
        raise ConfigError("Feed URL must not be empty")

    parsed = urlparse(cleaned)
    if parsed.scheme.lower() != "https":
        raise ConfigError(f"Feed URL must use https scheme: {cleaned!r}")
    if parsed.username is not None or parsed.password is not None:
        raise ConfigError(f"Feed URL must not include credentials: {cleaned!r}")
    try:
        port = parsed.port
    except ValueError as exc:
        raise ConfigError(f"Feed URL has invalid port: {cleaned!r}") from exc
    if port not in (None, 443):
        raise ConfigError(f"Feed URL must use standard HTTPS port (443): {cleaned!r}")

    host = (parsed.hostname or "").lower()
    allowed = {h.strip().lower() for h in allowed_hosts if h.strip()}
    if not host or host not in allowed:
        raise ConfigError(f"Feed host {host!r} is not in ALLOWED_FEED_HOSTS")
    return cleaned


def _as_str_tuple(value: Any, name: str) -> tuple[str, ...]:
    if value is None:
        return ()
    if not isinstance(value, list):
        raise ConfigError(f"Filter {name!r} must be a list of strings")
    out: list[str] = []
    for item in value:
        if not isinstance(item, str):
            raise ConfigError(f"Filter {name!r} items must be strings")
        stripped = item.strip()
        if stripped:
            out.append(stripped)
    return tuple(out)


def _as_optional_limit(value: Any, name: str) -> int | None:
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ConfigError(f"Filter {name!r} must be an integer")
    if value in (0, -1):
        return None
    if value < -1:
        raise ConfigError(
            f"Filter {name!r} must be >= 0 (use 0 or -1 for unlimited)"
        )
    return value


def _as_tri_state(value: Any, name: str) -> str:
    if value is None:
        return "any"
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, str):
        norm = value.strip().lower()
        if norm in ("any", "true", "false"):
            return norm
    raise ConfigError(f"Filter {name!r} must be 'any', 'true', or 'false'")


def _as_date_str(value: Any, name: str) -> str | None:
    if value is None:
        return None
    if isinstance(value, datetime.date) and not isinstance(value, datetime.datetime):
        return value.isoformat()
    if not isinstance(value, str):
        raise ConfigError(f"Filter {name!r} must be YYYY-MM-DD string")
    cleaned = value.strip()
    if not cleaned:
        return None
    try:
        parsed = datetime.date.fromisoformat(cleaned)
    except ValueError as exc:
        raise ConfigError(f"Filter {name!r} must be YYYY-MM-DD, got {value!r}") from exc
    return parsed.isoformat()


@dataclass(frozen=True)
class Filters:
    """Declarative entry filters configured in ``[filters]``."""

    required_relationships: tuple[str, ...] = ()
    excluded_relationships: tuple[str, ...] = ()
    required_tags: tuple[str, ...] = ()
    excluded_tags: tuple[str, ...] = ()
    required_match: str = "all"
    languages: tuple[str, ...] = ()
    words_min: int | None = None
    words_max: int | None = None
    complete: str = "any"
    crossover: str = "any"
    min_kudos: int | None = None
    published_since: str | None = None
    published_until: str | None = None
    updated_since: str | None = None
    updated_until: str | None = None

    @classmethod
    def from_table(
        cls, table: Mapping[str, Any], *, source: str = "<toml>"
    ) -> Filters:
        for key in sorted(table.keys()):
            if key not in _KNOWN_FILTER_KEYS:
                logger.warning("Unknown filter key %r in %s", key, source)

        req_match_raw = table.get("required_match", "all")
        if not isinstance(req_match_raw, str) or req_match_raw.strip().lower() not in (
            "all",
            "any",
        ):
            raise ConfigError("Filter 'required_match' must be 'all' or 'any'")
        req_match = req_match_raw.strip().lower()

        words_min = _as_optional_limit(table.get("words_min"), "words_min")
        words_max = _as_optional_limit(table.get("words_max"), "words_max")
        if words_min is not None and words_max is not None and words_max < words_min:
            raise ConfigError("Filter 'words_max' must be >= 'words_min'")

        pub_since = _as_date_str(table.get("published_since"), "published_since")
        pub_until = _as_date_str(table.get("published_until"), "published_until")
        if pub_since and pub_until and pub_until < pub_since:
            raise ConfigError("Filter 'published_until' must be >= 'published_since'")

        upd_since = _as_date_str(table.get("updated_since"), "updated_since")
        upd_until = _as_date_str(table.get("updated_until"), "updated_until")
        if upd_since and upd_until and upd_until < upd_since:
            raise ConfigError("Filter 'updated_until' must be >= 'updated_since'")

        return cls(
            required_relationships=_as_str_tuple(
                table.get("required_relationships"), "required_relationships"
            ),
            excluded_relationships=_as_str_tuple(
                table.get("excluded_relationships"), "excluded_relationships"
            ),
            required_tags=_as_str_tuple(table.get("required_tags"), "required_tags"),
            excluded_tags=_as_str_tuple(table.get("excluded_tags"), "excluded_tags"),
            required_match=req_match,
            languages=_as_str_tuple(table.get("languages"), "languages"),
            words_min=words_min,
            words_max=words_max,
            complete=_as_tri_state(table.get("complete"), "complete"),
            crossover=_as_tri_state(table.get("crossover"), "crossover"),
            min_kudos=_as_optional_limit(table.get("min_kudos"), "min_kudos"),
            published_since=pub_since,
            published_until=pub_until,
            updated_since=upd_since,
            updated_until=upd_until,
        )


@dataclass(frozen=True)
class FeedConfig:
    """Validated AO3 Atom feed subscription definition."""

    key: str
    path: Path
    name: str
    url: str
    enabled: bool = True
    poll_interval: int = 900
    backfill_pages: int = 0
    filters: Filters = field(default_factory=Filters)


def load_feed_file(path: Path, allowed_hosts: Iterable[str]) -> FeedConfig:
    """Load and validate a single ``*.toml`` feed definition file."""
    try:
        data = tomllib.loads(path.read_text(encoding="utf-8"))
    except (OSError, tomllib.TOMLDecodeError) as exc:
        raise ConfigError(f"Failed to parse {path.name}: {exc}") from exc

    feed_tbl = data.get("feed")
    if not isinstance(feed_tbl, dict):
        raise ConfigError(f"{path.name}: missing [feed] table")

    for key in sorted(feed_tbl.keys()):
        if key not in _KNOWN_FEED_KEYS:
            logger.warning("Unknown feed key %r in %s", key, path.name)

    raw_url = feed_tbl.get("url")
    if not isinstance(raw_url, str):
        raise ConfigError(f"{path.name}: [feed].url must be a string")
    url = validate_feed_url(raw_url, allowed_hosts)

    raw_name = feed_tbl.get("name", path.stem)
    if not isinstance(raw_name, str) or not raw_name.strip():
        raise ConfigError(f"{path.name}: [feed].name must be a non-empty string")
    name = raw_name.strip()

    enabled = feed_tbl.get("enabled", True)
    if not isinstance(enabled, bool):
        raise ConfigError(f"{path.name}: [feed].enabled must be a boolean")

    if "poll_interval" in feed_tbl:
        poll_interval = feed_tbl["poll_interval"]
        if "poll_interval_seconds" in feed_tbl:
            logger.warning(
                "%s: both 'poll_interval' and 'poll_interval_seconds' set; using 'poll_interval'",
                path.name,
            )
    elif "poll_interval_seconds" in feed_tbl:
        poll_interval = feed_tbl["poll_interval_seconds"]
    else:
        poll_interval = 900
    if isinstance(poll_interval, bool) or not isinstance(poll_interval, int):
        raise ConfigError(f"{path.name}: [feed].poll_interval must be an integer")
    if poll_interval < 60:
        raise ConfigError(f"{path.name}: [feed].poll_interval must be >= 60")

    backfill_pages = feed_tbl.get("backfill_pages", 0)
    if isinstance(backfill_pages, bool) or not isinstance(backfill_pages, int):
        raise ConfigError(f"{path.name}: [feed].backfill_pages must be an integer")
    if not (0 <= backfill_pages <= 20):
        raise ConfigError(f"{path.name}: [feed].backfill_pages must be in 0..20")

    filters_tbl = data.get("filters")
    if filters_tbl is None:
        filters = Filters()
    elif isinstance(filters_tbl, dict):
        filters = Filters.from_table(filters_tbl, source=path.name)
    else:
        raise ConfigError(f"{path.name}: [filters] must be a table")

    return FeedConfig(
        key=path.stem,
        path=path,
        name=name,
        url=url,
        enabled=enabled,
        poll_interval=poll_interval,
        backfill_pages=backfill_pages,
        filters=filters,
    )


def scan_feeds(
    feeds_dir: Path, allowed_hosts: Iterable[str]
) -> tuple[list[FeedConfig], list[str]]:
    """Scan ``feeds_dir`` for ``*.toml`` files, isolating per-file errors."""
    feeds_path = Path(feeds_dir)
    if not feeds_path.is_dir():
        return [], []

    configs: list[FeedConfig] = []
    errors: list[str] = []
    seen_urls: dict[str, Path] = {}

    for path in sorted(feeds_path.glob("*.toml")):
        if path.name.startswith(".") or not path.is_file():
            continue
        try:
            cfg = load_feed_file(path, allowed_hosts)
        except ConfigError as exc:
            msg = str(exc)
            if msg.startswith(f"{path.name}:") or msg.startswith(f"Failed to parse {path.name}:"):
                errors.append(msg)
            else:
                errors.append(f"{path.name}: {msg}")
            continue

        prev = seen_urls.get(cfg.url)
        if prev is not None:
            errors.append(
                f"{path.name}: duplicate feed url {cfg.url!r} (already in {prev.name})"
            )
            continue

        seen_urls[cfg.url] = path
        configs.append(cfg)

    return configs, errors
