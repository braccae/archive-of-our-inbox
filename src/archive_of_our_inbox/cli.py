"""CLI argument parsing and unified Twisted lifecycle for archive-of-our-inbox."""

from __future__ import annotations

import argparse
import json
import logging
import shutil
import signal
import sys
import threading
import urllib.error
import urllib.request
from pathlib import Path
from typing import Any

from twisted.cred import portal
from twisted.internet import defer, reactor, task, threads

from archive_of_our_inbox.backends.git_sync import GitMaildirController, redact_remote_url
from archive_of_our_inbox.backends.maildir_mailbox import MaildirMailbox
from archive_of_our_inbox.backends.sqlite_mailbox import MailStore, SqliteMailbox
from archive_of_our_inbox.config import AppConfig, load_config
from archive_of_our_inbox.imap.protocol import IMAPServerFactory
from archive_of_our_inbox.imap.realm import AcceptAnyLogin, MultiAccountRealm
from archive_of_our_inbox.imap.tls import build_tls_options
from archive_of_our_inbox.poller.feeds import scan_feeds
from archive_of_our_inbox.poller.runner import run_loop, run_once
from archive_of_our_inbox.poller.search_to_feed import search_url_to_toml
from archive_of_our_inbox.poller.state import State

logger = logging.getLogger(__name__)
_SUBCOMMANDS = frozenset(
    {"serve", "check", "status", "health", "poll-once", "search-to-feed"}
)


def _configure_logging(level_name: str = "INFO", *, verbose: bool = False) -> None:
    level = (
        logging.DEBUG
        if verbose
        else getattr(logging, level_name.strip().upper(), logging.INFO)
    )
    logging.basicConfig(
        level=level,
        format="%(asctime)s %(levelname)s [%(name)s] %(message)s",
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="archive-of-our-inbox",
        description="Unified multi-account IMAP/IMAPS server for AO3 feeds and Git-backed Maildir",
    )
    sub = parser.add_subparsers(dest="command")

    p_serve = sub.add_parser("serve", help="Run the unified IMAP/IMAPS server")
    p_serve.add_argument(
        "--imap-only",
        "--no-poller",
        dest="imap_only",
        action="store_true",
        help="Do not start the AO3 feed poller background thread",
    )
    p_serve.add_argument("--feed", default=None, help="Restrict poller to one feed key")
    p_serve.add_argument("--verbose", action="store_true", help="Enable debug logging")

    sub.add_parser("check", help="Validate all feed TOML files in FEEDS_DIR")
    sub.add_parser("status", help="Show feeds DB, mailbox, and subscriptions status")
    sub.add_parser("health", help="Check FlareSolverr reachability")

    p_poll = sub.add_parser("poll-once", help="Run one synchronous poll pass and exit")
    p_poll.add_argument("--feed", default=None, help="Restrict to one feed key")
    p_poll.add_argument("--backfill", type=int, default=None, help="Override backfill pages")
    p_poll.add_argument("--dry-run", action="store_true", help="Parse and filter without writing")
    p_poll.add_argument("--verbose", action="store_true", help="Enable debug logging")

    p_s2f = sub.add_parser(
        "search-to-feed",
        help="Convert an AO3 works search URL into a feed TOML file",
    )
    p_s2f.add_argument("search_url", help="AO3 works search URL")
    p_s2f.add_argument("-o", "--output", type=Path, default=None, help="Output TOML path")
    p_s2f.add_argument("--feed-url", default=None, help="Explicit Atom feed URL override")
    p_s2f.add_argument("--name", default=None, help="Explicit feed display name")

    return parser


def _cmd_check(config: AppConfig) -> int:
    feeds, errors = scan_feeds(config.feeds.feeds_dir, config.feeds.allowed_feed_hosts)
    for cfg in feeds:
        state_str = "enabled" if cfg.enabled else "disabled"
        print(f"OK {cfg.key} ({cfg.name}): {cfg.url} [{state_str}, interval={cfg.poll_interval}s]")
    for err in errors:
        print(f"ERROR {err}", file=sys.stderr)
    if not feeds and not errors:
        print(f"No feed TOML files found in {config.feeds.feeds_dir}")
    return 1 if errors else 0


def _cmd_status(config: AppConfig) -> int:
    print(f"Feeds enabled: {config.feeds.enabled}")
    if config.feeds.state_db.exists():
        state = State(config.feeds.state_db)
        try:
            feed_rows = state.status()
            print(f"Tracked feeds: {len(feed_rows)} (works sent: {state.works_count()})")
            for row in feed_rows:
                print(
                    f"  - {row['name'] or row['feed_id']}: "
                    f"last_ok={row['last_ok_at'] or 'never'} "
                    f"last_error={row['last_error'] or 'none'}"
                )
        finally:
            state.close()
    else:
        print(f"State DB not present: {config.feeds.state_db}")

    if config.feeds.mail_db.exists():
        mail = MailStore(config.feeds.mail_db)
        try:
            print(f"Feeds mailbox: total={mail.count()} unseen={mail.unseen()}")
        finally:
            mail.close()
    else:
        print(f"Mail DB not present: {config.feeds.mail_db}")

    print(f"Subscriptions enabled: {config.subscriptions.enabled}")
    if config.subscriptions.git_maildir.exists():
        mbox = MaildirMailbox(
            config.subscriptions.git_maildir,
            uidmap_path=config.subscriptions.uidmap_path,
        )
        try:
            print(
                f"Subscriptions Maildir: total={mbox.getMessageCount()} "
                f"unseen={mbox.getUnseenCount()} uidvalidity={mbox.getUIDValidity()}"
            )
        finally:
            mbox.destroy()
    elif config.subscriptions.uidmap_path.exists():
        try:
            uidmap = json.loads(config.subscriptions.uidmap_path.read_text(encoding="utf-8"))
            print(f"Subscriptions uidmap UIDVALIDITY={uidmap.get('uidvalidity')}")
        except (OSError, ValueError):
            print(f"Subscriptions uidmap unreadable: {config.subscriptions.uidmap_path}")
    else:
        print(f"Subscriptions Maildir not present: {config.subscriptions.git_maildir}")
    return 0


def _cmd_health(config: AppConfig) -> int:
    url = f"{config.feeds.flaresolverr_url.rstrip('/')}/"
    try:
        with urllib.request.urlopen(url, timeout=10.0) as resp:
            status = getattr(resp, "status", 200)
            print(f"FlareSolverr OK: HTTP {status} ({url})")
            return 0 if 200 <= status < 400 else 1
    except urllib.error.HTTPError as exc:
        print(f"FlareSolverr error: HTTP {exc.code} ({url})", file=sys.stderr)
        return 1
    except (urllib.error.URLError, TimeoutError, OSError) as exc:
        print(f"FlareSolverr unreachable ({url}): {exc}", file=sys.stderr)
        return 1


def _cmd_search_to_feed(args: argparse.Namespace) -> int:
    try:
        toml_text, warnings = search_url_to_toml(
            args.search_url, feed_url=args.feed_url, name=args.name
        )
    except ValueError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    for warn in warnings:
        print(f"Warning: {warn}", file=sys.stderr)

    if args.output is not None:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(toml_text, encoding="utf-8")
    else:
        sys.stdout.write(toml_text)
    return 0


def _cmd_serve(config: AppConfig, args: argparse.Namespace) -> int:
    _configure_logging(config.log_level, verbose=bool(getattr(args, "verbose", False)))
    config.validate_for_serve()

    feeds_box: SqliteMailbox | None = None
    subscriptions_box: MaildirMailbox | None = None
    ephemeral_box: MaildirMailbox | None = None
    git_controller: GitMaildirController | None = None
    open_boxes: list[Any] = []
    enabled_accounts: list[str] = []

    if config.feeds.enabled:
        feeds_box = SqliteMailbox(config.feeds.mail_db)
        open_boxes.append(feeds_box)
        enabled_accounts.append("feeds")
        logger.info(
            "Enabled account feeds: mail_db=%s state_db=%s feeds_dir=%s messages=%d unseen=%d",
            config.feeds.mail_db,
            config.feeds.state_db,
            config.feeds.feeds_dir,
            feeds_box.getMessageCount(),
            feeds_box.getUnseenCount(),
        )

    if config.subscriptions.enabled:
        git_controller = GitMaildirController(
            config.subscriptions.git_repo,
            maildir_path=config.subscriptions.git_maildir,
            uidmap_path=config.subscriptions.uidmap_path,
            delay_seconds=config.subscriptions.sync_delay,
            retry_delay=config.subscriptions.retry_delay,
            branch=config.subscriptions.git_branch,
            remote=config.subscriptions.git_remote,
            author_name=config.subscriptions.author_name,
            author_email=config.subscriptions.author_email,
            ssh_command=config.subscriptions.ssh_command,
        )
        git_controller.ensure_repo()
        subscriptions_box = MaildirMailbox(
            config.subscriptions.git_maildir,
            uidmap_path=config.subscriptions.uidmap_path,
            on_mutate=git_controller.schedule_sync,
            git_controller=git_controller,
        )
        open_boxes.append(subscriptions_box)
        enabled_accounts.append("subscriptions")
        remote_display = (
            redact_remote_url(config.subscriptions.git_remote)
            if config.subscriptions.git_remote
            else "<local-only>"
        )
        logger.info(
            "Enabled account subscriptions: repo=%s maildir=%s branch=%s remote=%s sync_delay=%.0fs messages=%d unseen=%d",
            config.subscriptions.git_repo,
            config.subscriptions.git_maildir,
            config.subscriptions.git_branch,
            remote_display,
            config.subscriptions.sync_delay,
            subscriptions_box.getMessageCount(),
            subscriptions_box.getUnseenCount(),
        )

    if config.ephemeral.enabled:
        if config.ephemeral.wipe_on_startup and config.ephemeral.maildir.exists():
            logger.info("Wiping ephemeral Maildir at %s", config.ephemeral.maildir)
            shutil.rmtree(config.ephemeral.maildir)
        ephemeral_box = MaildirMailbox(config.ephemeral.maildir)
        open_boxes.append(ephemeral_box)
        enabled_accounts.append("ephemeral")
        logger.info(
            "Enabled account ephemeral: maildir=%s wipe_on_startup=%s messages=%d",
            config.ephemeral.maildir,
            config.ephemeral.wipe_on_startup,
            ephemeral_box.getMessageCount(),
        )

    realm = MultiAccountRealm(
        feeds_box=feeds_box,
        subscriptions_box=subscriptions_box,
        git_controller=git_controller,
        ephemeral_box=ephemeral_box,
    )
    auth_portal = portal.Portal(realm, [AcceptAnyLogin()])
    factory = IMAPServerFactory(auth_portal)

    tls_options = build_tls_options(config.tls)
    if tls_options is not None:
        listener = reactor.listenSSL(
            config.imap_port, factory, tls_options, interface=config.imap_host
        )
        scheme = "IMAPS"
    else:
        listener = reactor.listenTCP(
            config.imap_port, factory, interface=config.imap_host
        )
        scheme = "IMAP"

    logger.info(
        "Listening (%s) on %s:%d (accounts=%s)",
        scheme,
        config.imap_host,
        config.imap_port,
        ",".join(enabled_accounts),
    )

    stop_event = threading.Event()
    poller_thread: threading.Thread | None = None
    if config.feeds.enabled and not getattr(args, "imap_only", False):
        only_feed = getattr(args, "feed", None)
        logger.info(
            "Starting AO3 feed poller: feeds_dir=%s tick=%.0fs min_gap=%.0fs flaresolverr=%s%s",
            config.feeds.feeds_dir,
            config.feeds.tick_seconds,
            config.feeds.min_request_gap_seconds,
            config.feeds.flaresolverr_url,
            f" only={only_feed!r}" if only_feed else "",
        )
        poller_thread = threading.Thread(
            target=run_loop,
            args=(config.feeds,),
            kwargs={"only": only_feed, "stop_event": stop_event},
            daemon=True,
            name="ao3-poller",
        )
        poller_thread.start()
    elif config.feeds.enabled:
        logger.info("AO3 feed poller disabled (--imap-only)")

    prune_call: task.LoopingCall | None = None
    if (
        subscriptions_box is not None
        and config.subscriptions.retention_days > 0
        and config.subscriptions.prune_interval > 0
    ):
        logger.info(
            "Scheduled subscriptions retention prune every %.0fs (retention=%dd)",
            config.subscriptions.prune_interval,
            config.subscriptions.retention_days,
        )
        prune_call = task.LoopingCall(
            subscriptions_box.prune_seen, config.subscriptions.retention_days
        )
        prune_call.start(config.subscriptions.prune_interval, now=False)

    shutting_down = False
    forced_exit = False

    def _force_stop() -> None:
        nonlocal forced_exit
        forced_exit = True
        logger.warning("Graceful shutdown timed out; forcing reactor stop")
        if reactor.running:
            reactor.stop()

    def _initiate_shutdown() -> None:
        nonlocal shutting_down
        if shutting_down:
            return
        shutting_down = True
        logger.info("Initiating graceful shutdown")

        if prune_call is not None and prune_call.running:
            prune_call.stop()
        stop_event.set()

        waiters: list[defer.Deferred[Any]] = [
            defer.maybeDeferred(listener.stopListening)
        ]
        watchdog = reactor.callLater(30.0, _force_stop)

        if poller_thread is not None and poller_thread.is_alive():
            logger.info("Waiting for AO3 feed poller thread to stop")
            waiters.append(threads.deferToThread(poller_thread.join, 5.0))
        if git_controller is not None:
            logger.info("Flushing pending Git Maildir sync before shutdown")
            waiters.append(defer.maybeDeferred(git_controller.flush))

        done = defer.gatherResults(waiters, consumeErrors=True)

        def _finish(_res: Any) -> None:
            if watchdog.active():
                watchdog.cancel()
            for box in open_boxes:
                try:
                    box.destroy()
                except Exception:
                    logger.exception("Error closing mailbox %r", box)
            logger.info("Shutdown complete")
            if reactor.running:
                reactor.stop()

        done.addBoth(_finish)

    def _signal_handler(signum: int, _frame: Any) -> None:
        logger.info("Received signal %d", signum)
        if shutting_down:
            reactor.callFromThread(_force_stop)
            return
        reactor.callFromThread(_initiate_shutdown)

    signal.signal(signal.SIGTERM, _signal_handler)
    signal.signal(signal.SIGINT, _signal_handler)

    reactor.run(installSignalHandlers=False)
    return 1 if forced_exit else 0


def main(argv: list[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if not raw_argv:
        raw_argv = ["serve"]
    elif raw_argv[0] not in _SUBCOMMANDS and raw_argv[0] not in ("-h", "--help"):
        if raw_argv[0].startswith("-"):
            raw_argv = ["serve", *raw_argv]

    parser = _build_parser()
    args = parser.parse_args(raw_argv)

    if args.command == "search-to-feed":
        return _cmd_search_to_feed(args)

    try:
        config = load_config()
    except ValueError as exc:
        print(f"Configuration error: {exc}", file=sys.stderr)
        return 1

    if args.command == "check":
        return _cmd_check(config)
    if args.command == "status":
        return _cmd_status(config)
    if args.command == "health":
        return _cmd_health(config)
    if args.command == "poll-once":
        _configure_logging(config.log_level, verbose=bool(args.verbose))
        return run_once(
            config.feeds,
            only=args.feed,
            backfill=args.backfill,
            dry_run=bool(args.dry_run),
            verbose=bool(args.verbose),
        )
    if args.command == "serve":
        try:
            return _cmd_serve(config, args)
        except ValueError as exc:
            print(f"Startup error: {exc}", file=sys.stderr)
            return 1

    parser.print_help()
    return 1
