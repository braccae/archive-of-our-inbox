"""Unit tests for Atom parser, filters, language matching, TOML loading, State, and poller."""

from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from archive_of_our_inbox.backends.sqlite_mailbox import MailStore
from archive_of_our_inbox.config import FeedsConfig
from archive_of_our_inbox.poller.atom import (
    Entry,
    ParseError,
    detect_feed_format,
    filter_entry,
    language_matches,
    parse_feed,
    parse_summary,
)
from archive_of_our_inbox.poller.feeds import (
    ConfigError,
    FeedConfig,
    Filters,
    scan_feeds,
    validate_feed_url,
)
from archive_of_our_inbox.poller.flare import FetchError, flare_get, load_cookies
from archive_of_our_inbox.poller.html_works import parse_html_works
from archive_of_our_inbox.poller.message import build_message
from archive_of_our_inbox.poller.runner import poll_feed, write_status
from archive_of_our_inbox.poller.state import State, feed_id

FIXTURE_PATH = Path(__file__).parent / "fixtures" / "feed.atom"
HTML_FIXTURE_PATH = Path(__file__).parent / "fixtures" / "works.html"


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

    def test_unlimited_word_and_kudos_limits(self) -> None:
        for val in (0, -1):
            parsed = Filters.from_table(
                {"words_min": val, "words_max": val, "min_kudos": val}
            )
            self.assertIsNone(parsed.words_min)
            self.assertIsNone(parsed.words_max)
            self.assertIsNone(parsed.min_kudos)

        for max_val in (0, -1):
            combo = Filters.from_table({"words_min": 20000, "words_max": max_val})
            self.assertEqual(combo.words_min, 20000)
            self.assertIsNone(combo.words_max)

        with self.assertRaises(ConfigError):
            Filters.from_table({"words_min": 20000, "words_max": 10000})

        for key in ("words_min", "words_max", "min_kudos"):
            with self.assertRaises(ConfigError):
                Filters.from_table({key: -2})

        missing_stats_entry = Entry(
            **{
                **self.entries[0].__dict__,
                "words": None,
                "kudos": None,
            }
        )
        ok, reasons = filter_entry(
            missing_stats_entry,
            Filters(words_min=0, words_max=-1, min_kudos=0),
        )
        self.assertTrue(ok, reasons)

    def test_feed_alias_unknown_key_warning_and_no_double_prefix(self) -> None:
        allowed = ("archiveofourown.org",)
        feeds_dir = self.root / "feeds_opts"
        feeds_dir.mkdir()
        (feeds_dir / "alias.toml").write_text(
            '[feed]\nname = "Alias"\n'
            'url = "https://archiveofourown.org/tags/alias/works.atom"\n'
            "poll_interval_seconds = 300\n"
            'extra_field = "ignored"\n',
            encoding="utf-8",
        )
        (feeds_dir / "badbackfill.toml").write_text(
            '[feed]\nname = "Bad"\n'
            'url = "https://archiveofourown.org/tags/bad/works.atom"\n'
            "backfill_pages = 99\n",
            encoding="utf-8",
        )
        with self.assertLogs("archive_of_our_inbox.poller.feeds", level="WARNING") as cm:
            cfgs, errs = scan_feeds(feeds_dir, allowed)
        self.assertEqual(len(cfgs), 1)
        self.assertEqual(cfgs[0].poll_interval, 300)
        self.assertTrue(any("Unknown feed key 'extra_field'" in m for m in cm.output))
        self.assertEqual(len(errs), 1)
        self.assertTrue(errs[0].startswith("badbackfill.toml: [feed].backfill_pages"))
        self.assertNotIn("badbackfill.toml: badbackfill.toml:", errs[0])

    def test_poll_feed_logs_and_stops_backfill_on_duplicate_page(self) -> None:
        state = State(self.root / "state_log.sqlite")
        mail = MailStore(self.root / "mail_log.sqlite")
        cfg = FeedConfig(
            key="logfeed",
            path=self.root / "logfeed.toml",
            name="Log Feed",
            url="https://archiveofourown.org/tags/logfeed/works.atom",
            backfill_pages=3,
            filters=Filters(languages=("en",), words_min=1000),
        )
        feeds_cfg = FeedsConfig(
            feeds_dir=self.root,
            state_db=self.root / "state_log.sqlite",
            mail_db=self.root / "mail_log.sqlite",
            status_file=self.root / "status_log.json",
        )
        fetch_urls: list[str] = []

        def _fake_fetch(url: str, *_args: object, **_kw: object) -> str:
            fetch_urls.append(url)
            return self.atom_xml

        with self.assertLogs("archive_of_our_inbox.poller.runner", level="INFO") as cm:
            stats = poll_feed(cfg, state, mail, feeds_cfg, fetcher=_fake_fetch)

        self.assertEqual(stats, {"fetched": 3, "matched": 1, "sent": 1})
        self.assertEqual(len(fetch_urls), 2)
        joined = "\n".join(cm.output)
        self.assertIn("Polling feed logfeed", joined)
        self.assertIn("Feed logfeed page 1/4", joined)
        self.assertIn("Feed logfeed queued work 10001", joined)
        self.assertIn("stopping backfill early", joined)
        self.assertIn("filter_reasons=[", joined)
        state.close()
        mail.close()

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

    def test_parse_html_works_and_autodetect(self) -> None:
        html_text = HTML_FIXTURE_PATH.read_text(encoding="utf-8")
        self.assertEqual(detect_feed_format(self.atom_xml), "atom")
        self.assertEqual(detect_feed_format(html_text), "html")

        entries = parse_feed(html_text)
        self.assertEqual(len(entries), 5)
        self.assertEqual(entries, parse_html_works(html_text))

        w1, w2, w3, w4, w5 = entries
        self.assertEqual(w1.work_id, "20001")
        self.assertEqual(w1.url, "https://archiveofourown.org/works/20001")
        self.assertEqual(w1.title, "Clockwork Harbor")
        self.assertEqual(w1.author, "SyntheticAuthorOne")
        self.assertEqual(w1.updated, "2026-02-15T14:30:00Z")
        self.assertEqual(w1.updated_date, "2026-02-15")
        self.assertEqual(w1.published, "")
        self.assertIsNone(w1.published_date)
        self.assertEqual(w1.words, 34567)
        self.assertEqual((w1.chapters_done, w1.chapters_total), (29, 33))
        self.assertFalse(w1.complete)
        self.assertFalse(w1.crossover)
        self.assertEqual(w1.language, "English")
        self.assertEqual(w1.language_code, "en")
        self.assertEqual(w1.kudos, 150)
        self.assertEqual(w1.bookmarks, 25)
        self.assertEqual(w1.hits, 1200)
        self.assertEqual(w1.fandoms, ("Example Fandom",))
        self.assertEqual(w1.relationships, ("Char A/Char B",))
        self.assertEqual(w1.characters, ("Char A", "Char B"))
        self.assertEqual(w1.additional_tags, ("Slow Burn", "Hurt/Comfort"))
        self.assertEqual(w1.warnings, ("No Archive Warnings Apply",))
        self.assertEqual(w1.rating, "Teen And Up Audiences")
        self.assertEqual(w1.categories, ("Gen",))
        for tag in ("Gen", "Example Fandom", "Char A/Char B", "Char A", "Slow Burn", "Teen And Up Audiences"):
            self.assertIn(tag, w1.all_tags)

        # Gift recipient ignored; nested <li> inside summary does not break parsing.
        self.assertEqual(w2.work_id, "20002")
        self.assertEqual(w2.author, "SyntheticAuthorTwo")
        self.assertTrue(w2.complete)
        self.assertEqual((w2.chapters_done, w2.chapters_total), (4, 4))
        self.assertIn("<li>Bullet 1</li>", w2.summary_html)

        # Single-chapter complete with omitted kudos/bookmarks defaults to 0.
        self.assertEqual(w3.work_id, "20003")
        self.assertEqual(w3.words, 500)
        self.assertEqual((w3.chapters_done, w3.chapters_total), (1, 1))
        self.assertTrue(w3.complete)
        self.assertEqual(w3.kudos, 0)
        self.assertEqual(w3.bookmarks, 0)
        self.assertEqual(w3.categories, ())

        # Anonymous, 1/? WIP, crossover, multiple categories/warnings, French.
        self.assertEqual(w4.work_id, "20004")
        self.assertEqual(w4.author, "Anonymous")
        self.assertFalse(w4.complete)
        self.assertIsNone(w4.chapters_total)
        self.assertTrue(w4.crossover)
        self.assertEqual(w4.language, "Français")
        self.assertEqual(w4.language_code, "fr")
        self.assertEqual(w4.categories, ("F/M", "M/M"))
        self.assertEqual(w4.warnings, ("Graphic Depictions Of Violence", "Major Character Death"))

        # Multi-author.
        self.assertEqual(w5.work_id, "20005")
        self.assertEqual(w5.author, "SyntheticAuthorFive, SyntheticAuthorSix")
        self.assertTrue(w5.complete)

    def test_filter_html_works_entries(self) -> None:
        entries = parse_feed(HTML_FIXTURE_PATH.read_text(encoding="utf-8"))
        filters = Filters(
            languages=("en",),
            words_min=20000,
            words_max=None,
            min_kudos=10,
            excluded_tags=("Angst",),
        )
        matched_ids = [e.work_id for e in entries if filter_entry(e, filters)[0]]
        self.assertEqual(matched_ids, ["20001", "20002"])

        ok_char, _ = filter_entry(
            entries[0],
            Filters(required_tags=("Char A", "Gen", "Teen And Up Audiences")),
        )
        self.assertTrue(ok_char)

        ok_cross, _ = filter_entry(
            entries[3],
            Filters(crossover="true", complete="false", languages=("fr",)),
        )
        self.assertTrue(ok_cross)

        self.assertTrue(language_matches("Polski", ["pl"], entry_lang_code="pl"))
        self.assertFalse(language_matches("Polski", ["en"], entry_lang_code="pl"))

    def test_html_works_empty_and_error_pages(self) -> None:
        empty_valid = (
            '<!DOCTYPE html><html><head>'
            '<title>Example Fandom - Works | Archive of Our Own</title>'
            '</head><body><div id="main" class="works-index">'
            '<p>Sorry, there were no works found.</p>'
            '</div></body></html>'
        )
        self.assertEqual(parse_html_works(empty_valid), [])

        for bad in (
            "",
            "<html><head><title>404 Error | Archive of Our Own</title></head></html>",
            "<html><head><title>502 Bad Gateway</title></head></html>",
            "<html><body>Retry later</body></html>",
            "<html><head><title>Unrelated Site</title></head><body>hi</body></html>",
        ):
            with self.assertRaises(ParseError):
                parse_html_works(bad)

    def test_flare_get_error_pages(self) -> None:
        def _fake_urlopen(payload: dict[str, object]) -> mock.MagicMock:
            resp = mock.MagicMock()
            resp.status = 200
            resp.read.return_value = json.dumps(payload).encode("utf-8")
            resp.__enter__.return_value = resp
            resp.__exit__.return_value = False
            return resp

        cases = [
            {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "url": "https://archiveofourown.org/404",
                    "response": "<html><body>missing</body></html>",
                },
            },
            {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "url": "https://archiveofourown.org/tags/x/works",
                    "response": "<html><head><title>\n 404 Error | Archive of Our Own\n</title></head></html>",
                },
            },
            {
                "status": "ok",
                "solution": {
                    "status": 200,
                    "url": "https://archiveofourown.org/tags/x/works",
                    "response": "Retry later",
                },
            },
        ]
        for payload in cases:
            with mock.patch("urllib.request.urlopen", return_value=_fake_urlopen(payload)):
                with self.assertRaises(FetchError):
                    flare_get("https://archiveofourown.org/tags/x/works", "http://127.0.0.1:8191")

    def test_atom_summary_parses_categories_characters_rating_and_comma_words(self) -> None:
        summary = (
            "<p>Words: 51, Chapters: 1/27, Language: English</p>"
            "<ul>"
            "<li>Fandoms: <a class='tag'>Example Fandom</a></li>"
            "<li>Rating: <a class='tag'>Explicit</a></li>"
            "<li>Warnings: <a class='tag'>No Archive Warnings Apply</a></li>"
            "<li>Categories: <a class='tag'>M/M</a></li>"
            "<li>Characters: <a class='tag'>Char X</a>, <a class='tag'>Char Y</a></li>"
            "</ul>"
        )
        meta = parse_summary(summary)
        self.assertEqual(meta["words"], 51)
        self.assertEqual(meta["rating"], "Explicit")
        self.assertEqual(meta["categories"], ("M/M",))
        self.assertEqual(meta["characters"], ("Char X", "Char Y"))

        atom = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<entry><id>tag:archiveofourown.org,2005:Work/55555</id>"
            "<title>Atom Test</title>"
            "<published>2026-02-01T00:00:00Z</published>"
            "<updated>2026-02-01T00:00:00Z</updated>"
            "<link rel='alternate' href='https://archiveofourown.org/works/55555'/>"
            f"<summary type='html'>{summary.replace('<', '&lt;').replace('>', '&gt;')}</summary>"
            "</entry></feed>"
        )
        entries = parse_feed(atom)
        self.assertEqual(len(entries), 1)
        self.assertEqual(entries[0].words, 51)
        self.assertIn("Char X", entries[0].all_tags)
        self.assertIn("M/M", entries[0].all_tags)
        self.assertIn("Explicit", entries[0].all_tags)

    def test_poll_feed_warns_for_atom_min_kudos_and_backfill(self) -> None:
        atom_no_kudos = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<feed xmlns="http://www.w3.org/2005/Atom">'
            "<entry><id>tag:archiveofourown.org,2005:Work/77777</id>"
            "<title>No Kudos</title>"
            "<published>2026-02-01T00:00:00Z</published>"
            "<updated>2026-02-01T00:00:00Z</updated>"
            "<link rel='alternate' href='https://archiveofourown.org/works/77777'/>"
            "<summary type='html'>&lt;p&gt;Words: 25000, Chapters: 1/1, Language: English&lt;/p&gt;</summary>"
            "</entry></feed>"
        )
        state = State(self.root / "state_warn.sqlite")
        mail = MailStore(self.root / "mail_warn.sqlite")
        cfg = FeedConfig(
            key="atomwarn",
            path=self.root / "atomwarn.toml",
            name="Atom Warn",
            url="https://archiveofourown.org/tags/12345/feed.atom",
            backfill_pages=2,
            filters=Filters(min_kudos=10),
        )
        feeds_cfg = FeedsConfig(
            feeds_dir=self.root,
            state_db=self.root / "state_warn.sqlite",
            mail_db=self.root / "mail_warn.sqlite",
            status_file=self.root / "status_warn.json",
        )
        with self.assertLogs("archive_of_our_inbox.poller.runner", level="WARNING") as cm:
            stats = poll_feed(
                cfg,
                state,
                mail,
                feeds_cfg,
                fetcher=lambda *_a, **_kw: atom_no_kudos,
            )
        self.assertEqual(stats["sent"], 0)
        joined = "\n".join(cm.output)
        self.assertIn("omits kudos stats", joined)
        self.assertIn("ignores ?page=N pagination", joined)
        state.close()
        mail.close()


if __name__ == "__main__":
    unittest.main()
