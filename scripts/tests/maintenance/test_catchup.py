"""Offline arXiv daily-mailing fallback checks."""

import tempfile
import unittest

from scripts.maintenance.harvest import CachedHttpClient, HarvestConfig, ParseError, harvest
from scripts.tests.maintenance.test_harvest import FakeResponse, fixture


RECENT = "https://arxiv.org/list/hep-th/recent?skip=0&show=2000"
DAY1 = "https://arxiv.org/catchup/hep-th/2026-09-29?abs=False&page=1"
DAY2 = "https://arxiv.org/catchup/hep-th/2026-09-30?abs=False&page=1"


def section(name, identifier):
    return (
        f'<dl id="articles"><h3>{name} submissions (showing 1 of 1 entries)</h3>'
        f'<dt><a href="/abs/{identifier}">{identifier}</a>'
        f'<a href="/pdf/{identifier}">pdf</a></dt></dl>'
    )


class CatchupTests(unittest.TestCase):
    def setUp(self):
        self.pages = {
            RECENT: fixture("harvest_recent_complete.html")
            .replace("Recent submissions", "Theory")
            .replace("1 of 1", "1 of 2")
            .replace("Total of 3", "Total of 4"),
            DAY1: (
                "<h1>Catchup results for Theory on Tue, 29 Sep 2026</h1>"
                "Total of 3 entries for Tue, 29 Sep 2026"
                + section("New", "2609.19999")
                + section("Cross", "2609.19998")
                + section("Replacement", "2609.10001")
            ),
            DAY2: (
                "<h1>Catchup results for Theory on Wed, 30 Sep 2026</h1>"
                "Total of 2 entries for Wed, 30 Sep 2026"
                + section("New", "2609.20001")
                + section("Cross", "2609.20002")
            ),
            "https://arxiv.org/abs/2609.10001": fixture("harvest_abstract_v2.html"),
        }

    def collect(self, redirect=None):
        def opener(request, timeout):
            url = request.full_url
            final = redirect if url == DAY2 and redirect else url
            return FakeResponse(final, self.pages[url].encode())

        config = HarvestConfig.from_json({
            "listings": [{"name": "hep-th:recent", "url": RECENT}],
            "knownVersions": {"2609.10001": 1},
        })
        with tempfile.TemporaryDirectory() as directory:
            client = CachedHttpClient(directory, opener=opener, delay_seconds=0)
            return harvest(config, client=client)

    def test_all_mailing_days_replace_recent_and_hydrate_known_revisions(self):
        result = self.collect()
        listing = result["listings"][0]
        self.assertEqual(len(listing["batches"]), 5)
        self.assertEqual({item["source"] for item in listing["batches"]}, {"hep-th:catchup"})
        evidence = listing["reconciliation"]
        self.assertEqual(evidence["visibleRecentCount"], 3)
        self.assertEqual(evidence["claimedRecentCount"], 4)
        self.assertEqual(evidence["dailyUniqueNewAndCrossCount"], 4)
        self.assertEqual([p["url"] for p in evidence["catchupPages"]], [DAY2, DAY1])
        self.assertTrue(all(len(p["contentSha256"]) == 64 for p in evidence["catchupPages"]))
        self.assertEqual(result["candidateCount"], 1)
        self.assertIn("replacement", result["candidates"][0]["reasons"][0])

    def test_unconfirmed_source_or_wrong_page(self):
        for page, old, new in [
            (RECENT, "Total of 4", "Total of 5"),
            (RECENT, "1 of 2", "0 of 2"),
            (RECENT, "Tue, 29 Sep 2026", "malformed"),
            (DAY2, "Theory", "Experiment"),
            (DAY2, "30 Sep", "29 Sep"),
            (DAY2, "Total of 2", "Total of 3"),
            (DAY2, "Total of 2", "View page: 1 2 Total of 2"),
            (DAY2, "1 of 1", "1 of 2"),
            (DAY2, "1 of 1", "2 of 2"),
            (DAY2, "2609.20002", "2609.30001"),  # missing visible ID
            (DAY1, "2609.19998", "2609.20001"),  # too few unique new/cross IDs
            (DAY1, "Cross", "Unknown"),
        ]:
            with self.subTest(page=page, old=old, new=new):
                original = self.pages[page]
                self.pages[page] = original.replace(old, new)
                with self.assertRaises(ParseError):
                    self.collect()
                self.pages[page] = original

    def test_redirect_to_another_category_or_day(self):
        for url in (DAY1, DAY2.replace("hep-th", "hep-ph")):
            with self.subTest(url=url), self.assertRaises(ParseError):
                self.collect(redirect=url)
