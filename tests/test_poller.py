"""Unit tests for Atom parser, filters, language matching, TOML loading, State, and poller."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path

from archive_of_our_inbox.backends.sqlite_mailbox import MailStore
from archive_of_our_inbox.config import FeedsConfig
from archive_of_our_inbox.poller.atom import (
    Entry,
    filter_entry,
    language_matches,
    parse_feed,
)
from archive_of_our_inbox.poller.feeds import (
    ConfigError,
    FeedConfig,
    Filters,
    scan_feeds,
    validate_feed_url,
)
from archive_of_our_inbox.poller.flare import FetchError, load_cookies
from archive_of_our_inbox.poller.message import build_message
from archive_of_our_inbox.poller.runner import poll_feed, write_status
from archive_of_our_inbox.poller.state import State, feed_id

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "feed.atom"


class PollerTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)
        self.atom_xml = FIXTURE_PATH.read_text(encoding="utf-8")
        self.entries = parse_feed(self.atom_xml)

    def tearDown(self) -> None:
        self.tmp.cleanup()

    def test_parse_feed_fixture(self) -> None:
        self.assertEqual(len(self.entries), 3)
        e1, e2, e3 = self.entries

        self.assertEqual(e1.work_id, "10001")
        self.assertEqual(e1.words, 12345)
        self.assertEqual((e1.chapters_done, e1.chapters_total), (4, 4))
        self.assertTrue(e1.complete)
        self.assertFalse(e1.crossover)
        self.assertEqual(e1.language, "English")
        self.assertEqual(e1.kudos, 150)
        self.assertEqual(e1.bookmarks, 25)
        self.assertEqual(e1.hits, 1200)
        self.assertIn("Slow Burn", e1.all_tags)
        self.assertIn("Gen", e1.all_tags)

        self.assertEqual(e2.work_id, "10002")
        self.assertFalse(e2.complete)
        self.assertTrue(e2.crossover)
        self.assertEqual(e2.language, "Français")
        self.assertEqual(e2.published_date, "2026-03-01")
        self.assertEqual(e2.updated_date, "2026-03-05")

        self.assertEqual(e3.work_id, "10003")
        self.assertEqual(e3.words, 500)

    def test_language_matches_strict(self) -> None:
        self.assertTrue(language_matches("English", ["en"]))
        self.assertTrue(language_matches("Français", ["fr"]))
        self.assertTrue(language_matches("English", []))
        self.assertFalse(language_matches("English", ["fr"]))
        self.assertFalse(language_matches("Français", ["en"]))
        self.assertFalse(language_matches("", ["en"]))

    def test_filter_entry_boundaries(self) -> None:
        e1, e2, e3 = self.entries

        ok, reasons = filter_entry(
            e1,
            Filters(
                words_min=10000,
                words_max=20000,
                required_tags=("Slow Burn", "Hurt/Comfort"),
                required_match="all",
                excluded_tags=("Angst",),
                required_relationships=("Char A/Char B",),
                languages=("en",),
                complete="true",
                crossover="false",
                min_kudos=100,
                published_since="2026-01-01",
                published_until="2026-01-31",
                updated_since="2026-02-01",
                updated_until="2026-02-28",
            ),
        )
        self.assertTrue(ok, reasons)

        ok_any, _ = filter_entry(
            e1,
            Filters(required_tags=("Missing Tag", "Slow Burn"), required_match="any"),
        )
        self.assertTrue(ok_any)

        ok_fail, reasons_fail = filter_entry(
            e2,
            Filters(
                languages=("en",),
                complete="true",
                crossover="false",
                min_kudos=100,
                excluded_relationships=("Char C/Char D",),
            ),
        )
        self.assertFalse(ok_fail)
        self.assertEqual(
            set(reasons_fail),
            {"languages", "complete", "crossover", "min_kudos", "excluded_relationships"},
        )

        ok_words, reasons_words = filter_entry(e3, Filters(words_min=1000))
        self.assertFalse(ok_words)
        self.assertIn("words_min", reasons_words)

    def test_toml_validation_ssrf_and_duplicates(self) -> None:
        allowed = ("archiveofourown.org", "www.archiveofourown.org")
        self.assertEqual(
            validate_feed_url("https://archiveofourown.org/tags/example/works.atom", allowed),
            "https://archiveofourown.org/tags/example/works.atom",
        )
        for bad in (
            "http://archiveofourown.org/tags/x/works.atom",
            "https://user:pass@archiveofourown.org/tags/x/works.atom",
            "https://archiveofourown.org:8443/tags/x/works.atom",
            "https://evil.example/tags/x/works.atom",
        ):
            with self.assertRaises(ConfigError):
                validate_feed_url(bad, allowed)

        feeds_dir = self.root / "feeds"
        feeds_dir.mkdir()
        (feeds_dir / ".hidden.toml").write_text("broken = [", encoding="utf-8")
        (feeds_dir / "broken.toml").write_text("[feed]\nurl = 'http://bad'\n", encoding="utf-8")
        (feeds_dir / "a.toml").write_text(
            '[feed]\nname = "A"\nurl = "https://archiveofourown.org/tags/a/works.atom"\n'
            "poll_interval = 300\nbackfill_pages = 2\n",
            encoding="utf-8",
        )
        (feeds_dir / "b.toml").write_text(
            '[feed]\nname = "Dup"\nurl = "https://archiveofourown.org/tags/a/works.atom"\n',
            encoding="utf-8",
        )
        cfgs, errs = scan_feeds(feeds_dir, allowed)
        self.assertEqual(len(cfgs), 1)
        self.assertEqual(cfgs[0].key, "a")
        self.assertEqual(len(errs), 2)

    def test_state_mailstore_build_message_and_status(self) -> None:
        state = State(self.root / "state.sqlite")
        mail = MailStore(self.root / "mail.sqlite")
        cfg = FeedConfig(
            key="example",
            path=self.root / "example.toml",
            name="Example Fandom",
            url="https://archiveofourown.org/tags/example-fandom/works.atom",
            filters=Filters(languages=("en",), words_min=1000),
        )
        feeds_cfg = FeedsConfig(
            feeds_dir=self.root,
            state_db=self.root / "state.sqlite",
            mail_db=self.root / "mail.sqlite",
            status_file=self.root / "status.json",
        )

        stats = poll_feed(
            cfg,
            state,
            mail,
            feeds_cfg,
            fetcher=lambda *_args, **_kw: self.atom_xml,
        )
        self.assertEqual(stats, {"fetched": 3, "matched": 1, "sent": 1})
        self.assertEqual(mail.count(), 1)

        # Second poll without updates must dedupe.
        stats2 = poll_feed(
            cfg,
            state,
            mail,
            feeds_cfg,
            fetcher=lambda *_args, **_kw: self.atom_xml,
        )
        self.assertEqual(stats2["sent"], 0)
        self.assertEqual(mail.count(), 1)

        # RESEND_ON_UPDATE sends updated entry.
        updated_entry = Entry(
            **{
                **self.entries[0].__dict__,
                "updated": "2026-02-20T00:00:00Z",
            }
        )
        fid = feed_id(cfg.url)
        self.assertFalse(state.should_send(updated_entry, fid, resend_on_update=False))
        self.assertTrue(state.should_send(updated_entry, fid, resend_on_update=True))

        msg = build_message(cfg, self.entries[0], "feeds@localhost", "Archive <feeds@localhost>")
        plain = msg.get_body(preferencelist=("plain",)).get_content()
        html_part = msg.get_body(preferencelist=("html",)).get_content()
        self.assertIn("Story URL: https://archiveofourown.org/works/10001", plain)
        self.assertIn('href="https://archiveofourown.org/works/10001"', html_part)

        status_path = self.root / "status.json"
        write_status(status_path, {"ok": True, "feeds": state.status()})
        self.assertTrue(json.loads(status_path.read_text(encoding="utf-8"))["ok"])

        self.assertIsNone(load_cookies(self.root / "missing.json"))
        bad_cookies = self.root / "bad.json"
        bad_cookies.write_text('{"not": "a list"}', encoding="utf-8")
        self.assertIsNone(load_cookies(bad_cookies))

        with self.assertRaises(FetchError):
            raise FetchError("boom")

        state.close()
        mail.close()


if __name__ == "__main__":
    unittest.main()
