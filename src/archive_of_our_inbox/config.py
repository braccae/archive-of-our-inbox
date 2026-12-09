"""Typed application configuration loaded from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from typing import Mapping

VALID_LOG_LEVELS = frozenset({"DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL"})


def parse_bool(value: str | None, default: bool) -> bool:
    """Parse an environment boolean string using standard falsey literals."""
    if value is None:
        return default
    cleaned = value.strip()
    if not cleaned:
        return default
    return cleaned.lower() not in ("0", "false", "no", "off")


def _optional_path(value: str | None) -> Path | None:
    if value is None:
        return None
    cleaned = value.strip()
    return Path(cleaned) if cleaned else None


def _parse_int(value: str | None, default: int, name: str) -> int:
    if value is None or not value.strip():
        return default
    try:
        return int(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid integer for {name}: {value!r}") from exc


def _parse_float(value: str | None, default: float, name: str) -> float:
    if value is None or not value.strip():
        return default
    try:
        return float(value.strip())
    except ValueError as exc:
        raise ValueError(f"Invalid number for {name}: {value!r}") from exc


@dataclass(frozen=True)
class TLSConfig:
    """Server TLS configuration."""

    enabled: bool = True
    cert_path: Path | None = None
    key_path: Path | None = None
    cert_out_path: Path | None = None

    def __post_init__(self) -> None:
        if (self.cert_path is None) != (self.key_path is None):
            raise ValueError(
                "IMAP_TLS_CERT and IMAP_TLS_KEY must either both be set or both be empty"
            )


@dataclass(frozen=True)
class FeedsConfig:
    """AO3 Atom/RSS poller and SQLite mailbox configuration."""

    enabled: bool = True
    feeds_dir: Path = Path("/feeds")
    state_db: Path = Path("/data/feeds/state.sqlite")
    mail_db: Path = Path("/data/feeds/mail.sqlite")
    status_file: Path = Path("/data/feeds/status.json")
    to_addr: str = "feeds@localhost"
    from_addr: str = "Archive of Our Inbox <feeds@localhost>"
    retention_days: int = 30
    flaresolverr_url: str = "http://127.0.0.1:8191"
    flare_max_timeout_ms: int = 60000
    min_request_gap_seconds: float = 15.0
    tick_seconds: float = 30.0
    resend_on_update: bool = False
    allowed_feed_hosts: tuple[str, ...] = ("archiveofourown.org", "www.archiveofourown.org")
    cookies_file: Path | None = None

    def __post_init__(self) -> None:
        if self.retention_days < 0:
            raise ValueError("FEEDS_RETENTION_DAYS must be >= 0")
        if self.flare_max_timeout_ms <= 0:
            raise ValueError("FLARE_MAX_TIMEOUT_MS must be > 0")
        if self.min_request_gap_seconds < 0:
            raise ValueError("MIN_REQUEST_GAP_SECONDS must be >= 0")
        if self.tick_seconds < 5:
            raise ValueError("TICK_SECONDS must be >= 5")


@dataclass(frozen=True)
class SubscriptionsConfig:
    """Git-backed Maildir subscriptions configuration."""

    enabled: bool = True
    git_repo: Path = Path("/data/subscriptions")
    git_maildir: Path = Path("/data/subscriptions/Maildir")
    uidmap_path: Path = Path("/data/subscriptions/.uidmap.json")
    git_remote: str = ""
    git_branch: str = "main"
    sync_delay: float = 3600.0
    retry_delay: float = 60.0
    author_name: str = "Archive of Our Inbox"
    author_email: str = "archive-of-our-inbox@localhost"
    retention_days: int = 30
    prune_interval: float = 21600.0
    ssh_command: str | None = None

    def __post_init__(self) -> None:
        if self.sync_delay < 0:
            raise ValueError("GIT_SYNC_DELAY must be >= 0")
        if self.retry_delay < 0:
            raise ValueError("GIT_RETRY_DELAY must be >= 0")
        if self.retention_days < 0:
            raise ValueError("SUBSCRIPTIONS_RETENTION_DAYS must be >= 0")
        if self.prune_interval < 0:
            raise ValueError("PRUNE_INTERVAL must be >= 0")


@dataclass(frozen=True)
class EphemeralConfig:
    """Optional temporary smoke-test mailbox configuration."""

    enabled: bool = False
    maildir: Path = Path("/tmp/ephemeral-maildir")
    wipe_on_startup: bool = True


@dataclass(frozen=True)
class AppConfig:
    """Top-level configuration for ``archive-of-our-inbox``."""

    imap_host: str
    imap_port: int
    tls: TLSConfig
    feeds: FeedsConfig
    subscriptions: SubscriptionsConfig
    ephemeral: EphemeralConfig
    log_level: str = "INFO"

    def __post_init__(self) -> None:
        if not (1 <= self.imap_port <= 65535):
            raise ValueError(f"IMAP_PORT must be between 1 and 65535, got {self.imap_port}")
        if not isinstance(self.log_level, str) or self.log_level.strip().upper() not in VALID_LOG_LEVELS:
            raise ValueError(
                f"LOG_LEVEL must be one of {sorted(VALID_LOG_LEVELS)}, got {self.log_level!r}"
            )

    def validate_for_serve(self) -> None:
        """Ensure at least one mailbox backend is enabled before serving IMAP."""
        if not (self.feeds.enabled or self.subscriptions.enabled or self.ephemeral.enabled):
            raise ValueError(
                "At least one of FEEDS_ENABLED, SUBSCRIPTIONS_ENABLED, or EPHEMERAL_ENABLED must be true"
            )


def load_config(environ: Mapping[str, str] | None = None) -> AppConfig:
    """Build an :class:`AppConfig` from ``environ`` (defaults to ``os.environ``)."""
    env = os.environ if environ is None else environ

    tls_enabled = parse_bool(env.get("IMAP_TLS"), True)
    tls = TLSConfig(
        enabled=tls_enabled,
        cert_path=_optional_path(env.get("IMAP_TLS_CERT")),
        key_path=_optional_path(env.get("IMAP_TLS_KEY")),
        cert_out_path=_optional_path(env.get("IMAP_TLS_CERT_OUT")),
    )

    imap_host = (env.get("IMAP_HOST") or "127.0.0.1").strip() or "127.0.0.1"
    default_port = 993 if tls.enabled else 1143
    imap_port = _parse_int(env.get("IMAP_PORT"), default_port, "IMAP_PORT")

    hosts_raw = env.get("ALLOWED_FEED_HOSTS")
    if hosts_raw is None:
        allowed_hosts: tuple[str, ...] = ("archiveofourown.org", "www.archiveofourown.org")
    else:
        allowed_hosts = tuple(
            part.strip().lower() for part in hosts_raw.split(",") if part.strip()
        )

    feeds = FeedsConfig(
        enabled=parse_bool(env.get("FEEDS_ENABLED"), True),
        feeds_dir=Path((env.get("FEEDS_DIR") or "/feeds").strip() or "/feeds"),
        state_db=Path((env.get("STATE_DB") or "/data/feeds/state.sqlite").strip() or "/data/feeds/state.sqlite"),
        mail_db=Path((env.get("MAIL_DB") or "/data/feeds/mail.sqlite").strip() or "/data/feeds/mail.sqlite"),
        status_file=Path((env.get("STATUS_FILE") or "/data/feeds/status.json").strip() or "/data/feeds/status.json"),
        to_addr=(env.get("FEEDS_TO_ADDR") or "feeds@localhost").strip() or "feeds@localhost",
        from_addr=(env.get("FEEDS_FROM_ADDR") or "Archive of Our Inbox <feeds@localhost>").strip()
        or "Archive of Our Inbox <feeds@localhost>",
        retention_days=_parse_int(env.get("FEEDS_RETENTION_DAYS"), 30, "FEEDS_RETENTION_DAYS"),
        flaresolverr_url=(env.get("FLARESOLVERR_URL") or "http://127.0.0.1:8191").strip()
        or "http://127.0.0.1:8191",
        flare_max_timeout_ms=_parse_int(
            env.get("FLARE_MAX_TIMEOUT_MS"), 60000, "FLARE_MAX_TIMEOUT_MS"
        ),
        min_request_gap_seconds=_parse_float(
            env.get("MIN_REQUEST_GAP_SECONDS"), 15.0, "MIN_REQUEST_GAP_SECONDS"
        ),
        tick_seconds=_parse_float(env.get("TICK_SECONDS"), 30.0, "TICK_SECONDS"),
        resend_on_update=parse_bool(env.get("RESEND_ON_UPDATE"), False),
        allowed_feed_hosts=allowed_hosts,
        cookies_file=_optional_path(env.get("AO3_COOKIES_FILE")),
    )

    git_repo = Path((env.get("GIT_REPO") or "/data/subscriptions").strip() or "/data/subscriptions")
    git_maildir_raw = (env.get("GIT_MAILDIR") or "").strip()
    git_maildir = Path(git_maildir_raw) if git_maildir_raw else git_repo / "Maildir"
    uidmap_raw = (env.get("UIDMAP") or "").strip()
    uidmap_path = Path(uidmap_raw) if uidmap_raw else git_repo / ".uidmap.json"
    ssh_cmd_raw = (env.get("GIT_SSH_COMMAND") or "").strip()

    subscriptions = SubscriptionsConfig(
        enabled=parse_bool(env.get("SUBSCRIPTIONS_ENABLED"), True),
        git_repo=git_repo,
        git_maildir=git_maildir,
        uidmap_path=uidmap_path,
        git_remote=(env.get("GIT_REMOTE") or "").strip(),
        git_branch=(env.get("GIT_BRANCH") or "main").strip() or "main",
        sync_delay=_parse_float(env.get("GIT_SYNC_DELAY"), 3600.0, "GIT_SYNC_DELAY"),
        retry_delay=_parse_float(env.get("GIT_RETRY_DELAY"), 60.0, "GIT_RETRY_DELAY"),
        author_name=(env.get("GIT_AUTHOR_NAME") or "Archive of Our Inbox").strip()
        or "Archive of Our Inbox",
        author_email=(env.get("GIT_AUTHOR_EMAIL") or "archive-of-our-inbox@localhost").strip()
        or "archive-of-our-inbox@localhost",
        retention_days=_parse_int(
            env.get("SUBSCRIPTIONS_RETENTION_DAYS"), 30, "SUBSCRIPTIONS_RETENTION_DAYS"
        ),
        prune_interval=_parse_float(env.get("PRUNE_INTERVAL"), 21600.0, "PRUNE_INTERVAL"),
        ssh_command=ssh_cmd_raw if ssh_cmd_raw else None,
    )

    ephemeral = EphemeralConfig(
        enabled=parse_bool(env.get("EPHEMERAL_ENABLED"), False),
        maildir=Path((env.get("EPHEMERAL_MAILDIR") or "/tmp/ephemeral-maildir").strip() or "/tmp/ephemeral-maildir"),
        wipe_on_startup=parse_bool(env.get("WIPE_EPHEMERAL"), True),
    )

    log_level = (env.get("LOG_LEVEL") or "INFO").strip().upper() or "INFO"

    return AppConfig(
        imap_host=imap_host,
        imap_port=imap_port,
        tls=tls,
        feeds=feeds,
        subscriptions=subscriptions,
        ephemeral=ephemeral,
        log_level=log_level,
    )
