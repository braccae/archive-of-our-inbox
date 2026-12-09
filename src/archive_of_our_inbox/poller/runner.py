"""Poll loop, exponential backoff, status snapshots, and single-pass runner."""

from __future__ import annotations

import datetime
import json
import logging
import os
import threading
import time
from collections import Counter
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlparse, urlunparse

from archive_of_our_inbox.backends.sqlite_mailbox import MailStore
from archive_of_our_inbox.config import FeedsConfig
from archive_of_our_inbox.poller.atom import (
    ParseError,
    detect_feed_format,
    filter_entry,
    parse_feed,
)
from archive_of_our_inbox.poller.feeds import FeedConfig, scan_feeds
from archive_of_our_inbox.poller.flare import FetchError, flare_get, load_cookies
from archive_of_our_inbox.poller.message import build_message
from archive_of_our_inbox.poller.state import State, feed_id

logger = logging.getLogger(__name__)

_BACKOFF_INITIAL = 3600.0
_BACKOFF_MAX = 21600.0


class _StopRequested(Exception):
    """Internal sentinel raised when the poller loop is stopped while waiting."""


def _page_url(base_url: str, page: int) -> str:
    if page <= 1:
        return base_url
    parsed = urlparse(base_url)
    params = [(k, v) for k, v in parse_qsl(parsed.query, keep_blank_values=True) if k != "page"]
    params.append(("page", str(page)))
    return urlunparse(parsed._replace(query=urlencode(params)))


def write_status(path: Path, payload: Mapping[str, Any]) -> None:
    """Atomically write ``payload`` as JSON to ``path``."""
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = target.parent / f".{target.name}.tmp.{os.getpid()}.{threading.get_ident()}"
    with open(tmp_path, "w", encoding="utf-8") as handle:
        json.dump(dict(payload), handle, indent=2, sort_keys=True)
        handle.write("\n")
    os.replace(tmp_path, target)


def poll_feed(
    cfg: FeedConfig,
    state: State,
    mail: MailStore,
    config: FeedsConfig,
    *,
    pages: int | None = None,
    dry_run: bool = False,
    cookies: list[dict[str, Any]] | None = None,
    fetcher: Callable[..., str] = flare_get,
    wait_fn: Callable[[], None] | None = None,
) -> dict[str, int]:
    """Fetch, filter, dedupe, and enqueue messages for a single feed."""
    fid = feed_id(cfg.url)
    if pages is None:
        num_pages = 1 + cfg.backfill_pages if not state.is_known_feed(fid) else 1
    else:
        num_pages = max(1, int(pages))

    seen_in_poll: set[str] = set()
    fetched = 0
    matched = 0
    sent = 0
    filtered = 0
    deduped = 0
    filter_reasons: Counter[str] = Counter()

    logger.info(
        "Polling feed %s (%s): pages=%d%s url=%s",
        cfg.key,
        cfg.name,
        num_pages,
        " [dry-run]" if dry_run else "",
        cfg.url,
    )

    try:
        for page in range(1, num_pages + 1):
            if wait_fn is not None:
                wait_fn()
            page_started = time.monotonic()
            url = _page_url(cfg.url, page)
            body = fetcher(
                url,
                config.flaresolverr_url,
                max_timeout_ms=config.flare_max_timeout_ms,
                cookies=cookies,
            )
            fmt = detect_feed_format(body)
            entries = parse_feed(body)
            if page == 1 and fmt == "atom":
                if (
                    cfg.filters.min_kudos is not None
                    and cfg.filters.min_kudos > 0
                    and entries
                    and all(entry.kudos is None for entry in entries)
                ):
                    logger.warning(
                        "Feed %s uses an AO3 Atom feed which omits kudos stats; "
                        "min_kudos=%d will reject all entries — switch [feed].url to "
                        "the AO3 HTML /tags/<Tag>/works URL",
                        cfg.key,
                        cfg.filters.min_kudos,
                    )
                if num_pages > 1:
                    logger.warning(
                        "Feed %s uses an AO3 Atom feed which ignores ?page=N pagination "
                        "and only returns ~25 most recently created works — switch "
                        "[feed].url to the AO3 HTML /tags/<Tag>/works URL",
                        cfg.key,
                    )
            if not entries:
                logger.info(
                    "Feed %s page %d/%d returned 0 entries; stopping",
                    cfg.key,
                    page,
                    num_pages,
                )
                break

            page_new = 0
            page_matched = 0
            page_sent = 0
            page_filtered = 0
            page_deduped = 0

            for entry in entries:
                if entry.work_id in seen_in_poll:
                    continue
                seen_in_poll.add(entry.work_id)
                fetched += 1
                page_new += 1
                passed, reasons = filter_entry(entry, cfg.filters)
                if not passed:
                    filtered += 1
                    page_filtered += 1
                    filter_reasons.update(reasons)
                    logger.debug(
                        "Feed %s filtered work %s (%r): reasons=%s (words=%s lang=%s kudos=%s)",
                        cfg.key,
                        entry.work_id,
                        entry.title,
                        reasons,
                        entry.words,
                        entry.language,
                        entry.kudos,
                    )
                    continue
                matched += 1
                page_matched += 1
                if not state.should_send(
                    entry, fid, resend_on_update=config.resend_on_update
                ):
                    deduped += 1
                    page_deduped += 1
                    logger.debug(
                        "Feed %s skipped already-sent work %s (%r)",
                        cfg.key,
                        entry.work_id,
                        entry.title,
                    )
                    continue
                msg = build_message(cfg, entry, config.to_addr, config.from_addr)
                if not dry_run:
                    mail.add(msg, entry)
                    state.mark_sent(entry, fid)
                sent += 1
                page_sent += 1
                logger.info(
                    "Feed %s queued work %s: %r by %s (words=%s, lang=%s, kudos=%s)%s",
                    cfg.key,
                    entry.work_id,
                    entry.title,
                    entry.author or "Unknown",
                    entry.words if entry.words is not None else "unknown",
                    entry.language or "Unspecified",
                    entry.kudos if entry.kudos is not None else "unknown",
                    " [dry-run]" if dry_run else "",
                )

            page_elapsed = time.monotonic() - page_started
            logger.info(
                "Feed %s page %d/%d: parsed=%d new=%d matched=%d sent=%d filtered=%d deduped=%d (%.2fs)",
                cfg.key,
                page,
                num_pages,
                len(entries),
                page_new,
                page_matched,
                page_sent,
                page_filtered,
                page_deduped,
                page_elapsed,
            )
            if page > 1 and page_new == 0:
                logger.info(
                    "Feed %s page %d/%d had 0 new works (all duplicates); stopping backfill early",
                    cfg.key,
                    page,
                    num_pages,
                )
                break
    except (FetchError, ParseError) as exc:
        state.record_error(fid, cfg.url, cfg.name, str(exc))
        raise

    if not dry_run:
        state.record_ok(fid, cfg.url, cfg.name)

    reason_suffix = ""
    if filter_reasons:
        summary = ", ".join(
            f"{reason}={count}" for reason, count in sorted(filter_reasons.items())
        )
        reason_suffix = f" filter_reasons=[{summary}]"
    logger.info(
        "Polled %s (%s): fetched=%d matched=%d sent=%d deduped=%d filtered=%d%s",
        cfg.key,
        cfg.name,
        fetched,
        matched,
        sent,
        deduped,
        filtered,
        reason_suffix,
    )

    return {"fetched": fetched, "matched": matched, "sent": sent}


def _build_status_payload(
    state: State,
    mail: MailStore,
    config_errors: list[str],
) -> dict[str, Any]:
    return {
        "updated_at": datetime.datetime.now(datetime.timezone.utc).strftime(
            "%Y-%m-%dT%H:%M:%SZ"
        ),
        "mailbox": {
            "messages": mail.count(),
            "unseen": mail.unseen(),
        },
        "config_errors": list(config_errors),
        "feeds": state.status(),
    }


def run_once(
    config: FeedsConfig,
    *,
    only: str | None = None,
    backfill: int | None = None,
    dry_run: bool = False,
    verbose: bool = False,
) -> int:
    """Execute one synchronous poll pass across enabled feeds."""
    del verbose
    feeds, errors = scan_feeds(config.feeds_dir, config.allowed_feed_hosts)
    for err in errors:
        logger.error("Feed config error: %s", err)

    selected = [
        cfg
        for cfg in feeds
        if cfg.enabled and (only is None or cfg.key == only or cfg.name == only)
    ]
    if only is not None and not selected:
        logger.error("No enabled feed matching %r", only)
        return 1

    logger.info(
        "Starting poll-once pass: %d enabled feed(s) selected%s",
        len(selected),
        " [dry-run]" if dry_run else "",
    )

    cookies = load_cookies(config.cookies_file)
    state = State(config.state_db)
    mail = MailStore(config.mail_db)
    last_fetch_at: float | None = None

    def _rate_limit() -> None:
        nonlocal last_fetch_at
        if last_fetch_at is not None and config.min_request_gap_seconds > 0:
            elapsed = time.monotonic() - last_fetch_at
            remaining = config.min_request_gap_seconds - elapsed
            if remaining > 0:
                logger.debug("Rate limit: sleeping %.2fs before next request", remaining)
                time.sleep(remaining)
        last_fetch_at = time.monotonic()

    exit_code = 1 if errors else 0
    try:
        for cfg in selected:
            pages = (1 + backfill) if backfill is not None else None
            try:
                poll_feed(
                    cfg,
                    state,
                    mail,
                    config,
                    pages=pages,
                    dry_run=dry_run,
                    cookies=cookies,
                    wait_fn=_rate_limit,
                )
            except (FetchError, ParseError) as exc:
                logger.error("Poll failed for %s: %s", cfg.key, exc)
                exit_code = 1
        if not dry_run:
            write_status(config.status_file, _build_status_payload(state, mail, errors))
    finally:
        state.close()
        mail.close()

    return exit_code


def run_loop(
    config: FeedsConfig,
    *,
    only: str | None = None,
    stop_event: threading.Event | None = None,
) -> None:
    """Continuously poll feeds with hot-reload, global rate limiting, and backoff."""
    stop = stop_event if stop_event is not None else threading.Event()
    state = State(config.state_db)
    mail = MailStore(config.mail_db)

    next_due: dict[str, float] = {}
    backoffs: dict[str, float] = {}
    last_intervals: dict[str, int] = {}
    known_feeds: dict[str, tuple[str, str, bool, int, int, Any]] = {}
    last_fetch_at: float | None = None
    last_prune_at = time.monotonic()

    def _wait_rate_limit_or_stop() -> None:
        nonlocal last_fetch_at
        if stop.is_set():
            raise _StopRequested()
        if last_fetch_at is not None and config.min_request_gap_seconds > 0:
            elapsed = time.monotonic() - last_fetch_at
            remaining = config.min_request_gap_seconds - elapsed
            if remaining > 0:
                logger.debug(
                    "Rate limit: waiting %.2fs before next FlareSolverr request",
                    remaining,
                )
                if stop.wait(remaining):
                    raise _StopRequested()
        if stop.is_set():
            raise _StopRequested()
        last_fetch_at = time.monotonic()

    try:
        while not stop.is_set():
            now = time.monotonic()
            feeds, errors = scan_feeds(config.feeds_dir, config.allowed_feed_hosts)
            for err in errors:
                logger.warning("Feed config error: %s", err)

            current_feeds: dict[str, tuple[str, str, bool, int, int, Any]] = {}
            for cfg in feeds:
                sig = (
                    cfg.name,
                    cfg.url,
                    cfg.enabled,
                    cfg.poll_interval,
                    cfg.backfill_pages,
                    cfg.filters,
                )
                current_feeds[cfg.key] = sig
                prev = known_feeds.get(cfg.key)
                if prev is None:
                    logger.info(
                        "Feed discovered: %s (%s) enabled=%s interval=%ds backfill_pages=%d url=%s",
                        cfg.key,
                        cfg.name,
                        cfg.enabled,
                        cfg.poll_interval,
                        cfg.backfill_pages,
                        cfg.url,
                    )
                elif prev != sig:
                    logger.info(
                        "Feed reloaded: %s (%s) enabled=%s interval=%ds backfill_pages=%d",
                        cfg.key,
                        cfg.name,
                        cfg.enabled,
                        cfg.poll_interval,
                        cfg.backfill_pages,
                    )
            for removed_key in sorted(set(known_feeds) - set(current_feeds)):
                logger.info("Feed removed: %s", removed_key)
            known_feeds = current_feeds

            cookies = load_cookies(config.cookies_file)
            active_feeds = [
                cfg
                for cfg in feeds
                if cfg.enabled and (only is None or cfg.key == only or cfg.name == only)
            ]

            for cfg in active_feeds:
                if stop.is_set():
                    break
                fid = feed_id(cfg.url)
                prev_interval = last_intervals.get(fid)
                if prev_interval is not None and prev_interval != cfg.poll_interval:
                    next_due[fid] = min(
                        next_due.get(fid, now), time.monotonic() + cfg.poll_interval
                    )
                last_intervals[fid] = cfg.poll_interval

                due_at = next_due.get(fid, 0.0)
                if time.monotonic() < due_at:
                    continue

                try:
                    poll_feed(
                        cfg,
                        state,
                        mail,
                        config,
                        cookies=cookies,
                        wait_fn=_wait_rate_limit_or_stop,
                    )
                    backoffs.pop(fid, None)
                    next_due[fid] = time.monotonic() + cfg.poll_interval
                    logger.debug("Next poll for %s in %ds", cfg.key, cfg.poll_interval)
                except _StopRequested:
                    break
                except (FetchError, ParseError) as exc:
                    delay = min(
                        _BACKOFF_MAX,
                        max(_BACKOFF_INITIAL, backoffs.get(fid, _BACKOFF_INITIAL / 2.0) * 2.0),
                    )
                    backoffs[fid] = delay
                    next_due[fid] = time.monotonic() + delay
                    logger.warning(
                        "Poll error for %s (%s); backing off for %.0fs",
                        cfg.key,
                        exc,
                        delay,
                    )

            if config.retention_days > 0 and (time.monotonic() - last_prune_at) >= 3600.0:
                pruned = mail.prune_seen(config.retention_days)
                last_prune_at = time.monotonic()
                if pruned > 0:
                    logger.info("Pruned %d old seen messages from feeds mailbox", pruned)

            write_status(config.status_file, _build_status_payload(state, mail, errors))
            stop.wait(config.tick_seconds)
    finally:
        logger.info("AO3 feed poller stopped")
        state.close()
        mail.close()
