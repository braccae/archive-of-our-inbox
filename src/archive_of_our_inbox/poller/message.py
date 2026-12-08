"""Multipart RFC 5322 message builder for AO3 work notifications."""

from __future__ import annotations

import datetime
import email.message
import email.policy
import email.utils
import html

from archive_of_our_inbox.imap.mime import sanitize_header_value
from archive_of_our_inbox.poller.atom import Entry
from archive_of_our_inbox.poller.feeds import FeedConfig


def _updated_epoch(updated_str: str) -> int:
    cleaned = (updated_str or "").strip()
    if not cleaned:
        return 0
    if cleaned.endswith("Z"):
        cleaned = cleaned[:-1] + "+00:00"
    try:
        dt = datetime.datetime.fromisoformat(cleaned)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=datetime.timezone.utc)
        return int(dt.timestamp())
    except ValueError:
        return 0


def build_message(
    feed: FeedConfig,
    entry: Entry,
    to_addr: str,
    from_addr: str,
) -> email.message.EmailMessage:
    """Build a multipart text/plain + text/html email containing the AO3 story URL."""
    msg = email.message.EmailMessage(policy=email.policy.SMTP)

    safe_title = sanitize_header_value(entry.title or "Untitled Work")
    subject = f"[AO3] {safe_title}"[:200]
    epoch = _updated_epoch(entry.updated)
    safe_work_id = sanitize_header_value(entry.work_id)

    msg["From"] = sanitize_header_value(from_addr)
    msg["To"] = sanitize_header_value(to_addr)
    msg["Subject"] = subject
    msg["Date"] = email.utils.formatdate(localtime=True)
    msg["Message-ID"] = f"<ao3-{safe_work_id}-{epoch}@archive-of-our-inbox.local>"
    msg["X-AO3-Feed"] = sanitize_header_value(feed.name)
    msg["X-AO3-Work"] = safe_work_id

    words_text = str(entry.words) if entry.words is not None else "unknown"
    plain_lines = [
        f"Story URL: {entry.url}",
        f"Title: {entry.title}",
        f"Author: {entry.author or 'Unknown'}",
        f"Feed: {feed.name}",
        f"Rating: {entry.rating or 'Unspecified'}",
        f"Language: {entry.language or 'Unspecified'}",
        f"Words: {words_text}",
    ]
    if entry.fandoms:
        plain_lines.append(f"Fandoms: {', '.join(entry.fandoms)}")
    if entry.relationships:
        plain_lines.append(f"Relationships: {', '.join(entry.relationships)}")
    if entry.additional_tags:
        plain_lines.append(f"Tags: {', '.join(entry.additional_tags)}")

    plain_body = "\n".join(plain_lines) + "\n"
    msg.set_content(plain_body, subtype="plain", charset="utf-8")

    esc_url = html.escape(entry.url, quote=True)
    esc_title = html.escape(entry.title)
    esc_author = html.escape(entry.author or "Unknown")
    esc_feed = html.escape(feed.name)
    html_body = (
        "<!DOCTYPE html><html><body>"
        f'<p>Story URL: <a href="{esc_url}">{esc_url}</a></p>'
        f"<p><strong>{esc_title}</strong> by {esc_author}</p>"
        f"<p>Feed: {esc_feed} | Words: {html.escape(words_text)} | "
        f"Language: {html.escape(entry.language or 'Unspecified')}</p>"
        "</body></html>\n"
    )
    msg.add_alternative(html_body, subtype="html", charset="utf-8")
    return msg
