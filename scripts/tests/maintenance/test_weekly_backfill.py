from __future__ import annotations

import html
import json
import tempfile
import unittest
from pathlib import Path

from scripts.maintenance.harvest import (
    CachedHttpClient,
    HarvestConfig,
    HarvestError,
    _automatic_listing_backfills,
    harvest,
)
from scripts.maintenance.ledger import Ledger
from scripts.tests.maintenance.test_harvest import MappingOpener, fixture


RECENT = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
BACKFILL = (
    "https://arxiv.org/search/advanced?advanced=&terms-0-operator=AND"
    "&terms-0-term=hep-ph&terms-0-field=cross_list_category"
    "&classification-include_cross_list=include&date-filter_by=date_range"
    "&date-from_date=2026-09-26&date-to_date=2026-09-28"
    "&date-date_type=submitted_date&abstracts=hide&size=200"
    "&order=-announced_date_first"
)


def results(identifier: str, next_url: str = "") -> bytes:
    link = (
        f'<a class="pagination-next" href="{html.escape(next_url)}">Next</a>'
        if next_url else ""
    )
    return (
        f'<h1>2 results for: hep-ph</h1><ol><li class="arxiv-result">'
        f'<a href="/abs/{identifier}">arXiv:{identifier}</a></li></ol>{link}'
    ).encode()


class WeeklyBackfillTests(unittest.TestCase):
    def setUp(self) -> None:
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.temp = Path(temp.name)
        self.ledger = Ledger(self.temp / "state.sqlite3")
        self.addCleanup(self.ledger.close)
        self.ledger.initialize()
        self.ledger.set_metadata("last_completed_coverage", {"coverageEnd": "2026-09-28"})
        self.pages = {RECENT: fixture("harvest_recent_complete.html").encode()}

    def collect(self, through: str = "2026-09-30", **settings):
        config = HarvestConfig.from_json({
            "autoListingBackfills": True,
            "listings": [{"name": "hep-ph:recent", "url": RECENT}],
            **settings,
        })
        coverage = self.ledger.plan(through=through)["coverage"]
        run = self.ledger.start_run(
            kind="test",
            required_lanes=("listings", "searches"),
            coverage_start=coverage["start"],
            coverage_end=coverage["end"],
        )
        client = CachedHttpClient(
            self.temp / "cache", delay_seconds=0, opener=MappingOpener(self.pages)
        )
        return harvest(config, client=client, ledger=self.ledger, run_id=run["runId"])

    def test_scheduled_config_covers_categories_independently(self) -> None:
        default = Path(__file__).resolve().parents[2] / "maintenance" / "harvest.default.json"
        default_config = HarvestConfig.from_json(json.loads(default.read_text()))
        self.assertTrue(default_config.auto_listing_backfills)
        # hep-ex has one missing weekday. hep-th has a leading
        # weekend and Monday gap. Neither needs a search for the second weekend.
        sources = _automatic_listing_backfills(
            {
                "hep-th": {"dates": {"2026-12-08", "2026-12-09", "2026-12-10",
                                     "2026-12-11", "2026-12-14"}},
                "hep-ex": {"dates": {"2026-12-05", "2026-12-07", "2026-12-08",
                                     "2026-12-10", "2026-12-11", "2026-12-14"}},
            },
            (),
            start="2026-12-05",
            end="2026-12-14",
        )
        self.assertEqual(
            [(s.category, s.coverage_start, s.coverage_end) for s in sources],
            [
                ("hep-ex", "2026-12-09", "2026-12-09"),
                ("hep-th", "2026-12-05", "2026-12-07"),
            ],
        )

    def test_complete_pagination_records_proof_and_only_hydrates_known_revision(self) -> None:
        next_url = BACKFILL + "&start=1"
        self.pages[BACKFILL] = results("2609.12345", next_url)
        self.pages[next_url] = results("2609.10001")
        self.pages["https://arxiv.org/abs/2609.10001"] = fixture(
            "harvest_abstract_v2.html"
        ).encode()
        bundle = self.collect(knownVersions={"2609.10001": 1})
        self.assertEqual(bundle["candidateCount"], 1)
        self.assertEqual(bundle["candidates"][0]["version"], 2)
        self.assertEqual(bundle["coverage"]["evidence"]["hep-ph"]["earliest"], "2026-09-26")
        backfill = bundle["listings"][-1]
        self.assertTrue(backfill["automatic"])
        self.assertEqual(backfill["coverageEnd"], "2026-09-28")
        self.assertEqual([p["url"] for p in backfill["batches"]], [BACKFILL, next_url])
        self.assertNotIn("ids", backfill["batches"][0])
        self.assertEqual(
            self.ledger.get_metadata("last_completed_coverage")["coverageEnd"],
            "2026-09-28",
        )

    def test_explicit_interval_is_not_repeated(self) -> None:
        self.pages[BACKFILL] = b"<h1>0 results for: hep-ph</h1>"
        bundle = self.collect(listingBackfills=[{
            "name": "manual",
            "category": "hep-ph",
            "coverageStart": "2026-09-26",
            "coverageEnd": "2026-09-28",
            "url": BACKFILL,
        }])
        self.assertEqual([s["name"] for s in bundle["listings"]], ["hep-ph:recent", "manual"])

    def test_incomplete_search_leaves_lanes_unfinished(self) -> None:
        self.pages[BACKFILL] = results("2609.12345")
        with self.assertRaisesRegex(HarvestError, "page states 2"):
            self.collect()
        lanes = self.ledger.connection.execute("SELECT COUNT(*) FROM run_lanes")
        self.assertEqual(lanes.fetchone()[0], 0)

    def test_malformed_positive_count_cannot_be_treated_as_zero(self) -> None:
        self.pages[BACKFILL] = b"<h1>10 results for: hep-ph</h1>"
        with self.assertRaisesRegex(HarvestError, "no .arxiv-result"):
            self.collect()

    def test_next_link_cannot_change_category(self) -> None:
        next_url = BACKFILL.replace("hep-ph", "hep-th") + "&start=1"
        self.pages[BACKFILL] = results("2609.12345", next_url)
        with self.assertRaisesRegex(HarvestError, "changed its query"):
            self.collect()

    def test_stale_latest_announcement_still_fails(self) -> None:
        self.pages[BACKFILL] = b"<h1>0 results for: hep-ph</h1>"
        with self.assertRaisesRegex(HarvestError, "expected arXiv announcement"):
            self.collect(through="2026-10-01")
