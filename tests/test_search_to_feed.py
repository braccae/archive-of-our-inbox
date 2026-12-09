"""Unit tests for AO3 works search URL -> TOML generator."""

from __future__ import annotations

import tempfile
import tomllib
import unittest
from pathlib import Path

from archive_of_our_inbox.poller.feeds import load_feed_file
from archive_of_our_inbox.poller.search_to_feed import ao3_encode_tag, search_url_to_toml


class SearchToFeedTests(unittest.TestCase):
    def test_search_url_conversion_and_toml_validity(self) -> None:
        url = (
            "https://archiveofourown.org/works?"
            "tag_id=Example+Fandom"
            "&work_search%5Bother_tag_names%5D=Slow+Burn%2CHurt%2FComfort"
            "&work_search%5Bexcluded_tag_names%5D=Angst"
            "&work_search%5Blanguage_id%5D=en"
            "&work_search%5Bwords_from%5D=1000"
            "&work_search%5Bwords_to%5D=50000"
            "&work_search%5Bcomplete%5D=T"
            "&work_search%5Bcrossover%5D=F"
            "&work_search%5Bdate_from%5D=2026-01-01"
            "&work_search%5Bdate_to%5D=2026-12-31"
            "&work_search%5Bquery%5D=clockwork"
            "&work_search%5Brating_ids%5D=11"
        )
        toml_text, warnings = search_url_to_toml(url)
        self.assertEqual(len(warnings), 2)
        self.assertTrue(any("work_search[query]" in w for w in warnings))
        self.assertTrue(any("rating_ids" in w for w in warnings))

        parsed = tomllib.loads(toml_text)
        self.assertEqual(
            parsed["feed"]["url"],
            "https://archiveofourown.org/tags/Example%20Fandom/works",
        )
        self.assertEqual(parsed["filters"]["required_tags"], ["Slow Burn", "Hurt/Comfort"])
        self.assertEqual(parsed["filters"]["excluded_tags"], ["Angst"])
        self.assertEqual(parsed["filters"]["languages"], ["en"])
        self.assertEqual(parsed["filters"]["words_min"], 1000)
        self.assertEqual(parsed["filters"]["words_max"], 50000)
        self.assertEqual(parsed["filters"]["complete"], "true")
        self.assertEqual(parsed["filters"]["crossover"], "false")
        self.assertEqual(parsed["filters"]["updated_since"], "2026-01-01")
        self.assertEqual(parsed["filters"]["updated_until"], "2026-12-31")

        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "generated.toml"
            p.write_text(toml_text, encoding="utf-8")
            cfg = load_feed_file(p, ("archiveofourown.org",))
            self.assertEqual(cfg.name, "Example Fandom")

    def test_missing_tag_id_errors_unless_feed_url_given(self) -> None:
        with self.assertRaises(ValueError):
            search_url_to_toml("https://archiveofourown.org/works?work_search%5Blanguage_id%5D=en")

        toml_text, _ = search_url_to_toml(
            "https://archiveofourown.org/works?work_search%5Blanguage_id%5D=fr",
            feed_url="https://archiveofourown.org/tags/Example%20Fandom/works",
            name="Custom Name",
        )
        parsed = tomllib.loads(toml_text)
        self.assertEqual(parsed["feed"]["name"], "Custom Name")
        self.assertEqual(parsed["filters"]["languages"], ["fr"])

    def test_ao3_encode_tag_special_chars(self) -> None:
        self.assertEqual(
            ao3_encode_tag("Example (TV) / A & B . C #1 ?"),
            "Example%20(TV)%20*s*%20A%20*a*%20B%20*d*%20C%20*h*1%20*q*",
        )


if __name__ == "__main__":
    unittest.main()
