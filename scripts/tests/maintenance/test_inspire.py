from __future__ import annotations

import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch
from urllib.parse import parse_qs, urlsplit

from scripts.maintenance import inspire, Ledger, IncompleteRunError
from scripts.maintenance.harvest import CachedHttpClient, HarvestConfig, HarvestError, harvest
from scripts.tests.maintenance.test_harvest import MappingOpener, fixture


def page(number, total, ids):
    links = {"self": inspire.page_url(number)}
    if total > number * inspire.PAGE_SIZE:
        links["next"] = inspire.page_url(number + 1)
    rows = []
    for index, identifier in enumerate(ids):
        record = 1 + (number - 1) * inspire.PAGE_SIZE + index
        meta = {"control_number": record}
        if identifier:
            meta["arxiv_eprints"] = [{"value": identifier}]
        rows.append({"id": str(record), "metadata": meta})
    return {"links": links, "hits": {"total": total, "hits": rows}}


class InspireDiscoveryTests(unittest.TestCase):
    def discover(self, *pages, frontier=()):
        with patch.object(inspire, "_fetch_page", side_effect=pages), patch.object(
            inspire.time, "sleep"
        ):
            return inspire.discover(frontier, user_agent="test")

    def test_lz_query_and_legacy_cursor(self):
        url = urlsplit(inspire.page_url(1))
        self.assertEqual((url.netloc, url.path), ("inspirehep.net", "/api/literature"))
        self.assertEqual(parse_qs(url.query), {
            "q": ["refersto:recid:3199115"], "sort": ["mostrecent"], "size": ["100"],
            "page": ["1"], "fields": ["arxiv_eprints"],
        })
        self.assertEqual(inspire.SOURCE, "inspire:refersto:3199115")
        config = Path(__file__).resolve().parents[2] / "maintenance" / "harvest.default.json"
        self.assertTrue(HarvestConfig.from_json(json.loads(config.read_text())).inspire_citations)

    def test_frontier_and_journal_only_rows(self):
        ids = [f"2612.{n:05d}" for n in range(100)]
        p = page(1, 197, [None, ids[0]+"v1"] + ids[1:99])
        r = self.discover(p, frontier=(ids[10], ids[11]))
        self.assertEqual(r["newIds"], ids[:10])
        self.assertEqual(r["nextFrontier"], ids[:10])
        self.assertEqual(r["frontierReachedAtRank"], 12)
        self.assertEqual(len(r["pages"]), 1)
        self.assertEqual(self.discover(p, frontier=(ids[0],))["newIds"], [])

    def test_bootstrap_exhausts_all_pages(self):
        ids = [f"2612.{n:05d}" for n in range(101)]
        first, last = page(1, 101, ids[:100]), page(2, 101, ids[100:])
        r = self.discover(first, last)
        self.assertEqual(r["newIds"], ids)
        self.assertEqual(len(r["pages"]), 2)
        self.assertEqual(self.discover(first, last, frontier=(ids[100],))["newIds"], ids[:100])

    def test_cannot_claim_coverage_on_bad_pages_or_missing_frontier(self):
        first = page(1, 101, [f"2612.{n:05d}" for n in range(100)])
        last = page(2, 101, ["2612.41196"])
        last["hits"]["hits"][0].update(id="1", metadata={"control_number": 1})
        old = page(1, 1, ["2609.02823"])
        for pages in [
            (first, last), (first, page(2, 102, ["2612.41196"])),
            (page(1, 2, ["2612.41196"]),), (page(1, 1, ["bad"]),),
            (page(1, 0, []),), (page(1, 1, [None]),), ({"hits": None},),
            ({**old, "links": {"self": inspire.page_url(2)}},),
            ({**first, "links": {"self": inspire.page_url(1)}},),
        ]:
            with self.assertRaises(ValueError):
                self.discover(*pages)
        with self.assertRaisesRegex(ValueError, "committed frontier"):
            self.discover(old, frontier=("2612.41196",))

    def test_stage_only_after_hydration_and_never_promote_on_abort(self):
        with tempfile.TemporaryDirectory() as tmp, Ledger(Path(tmp) / "state") as ledger:
            ledger.initialize()
            window = ledger.plan(through="2026-09-30")["coverage"]
            run = ledger.start_run(
                coverage_start=window["start"], coverage_end=window["end"],
                required_lanes=("listings", "searches", "citation_discovery"),
            )["runId"]
            url = "https://arxiv.org/abs/2609.20001"
            config = HarvestConfig.from_json({"inspireCitations": True})
            client = CachedHttpClient(tmp, delay_seconds=0, opener=MappingOpener({
                url: fixture("harvest_abstract_v1.html").encode()
            }))
            with patch.object(inspire, "_fetch_page", return_value=page(1, 2, ["2609.20001"])):
                with self.assertRaises(HarvestError):
                    harvest(config, ledger=ledger, run_id=run, client=client)
            self.assertEqual(ledger.connection.execute("SELECT COUNT(*) FROM run_lanes").fetchone()[0], 0)
            self.assertEqual(ledger.connection.execute("SELECT COUNT(*) FROM cursor_updates").fetchone()[0], 0)
            with patch.object(inspire, "_fetch_page", return_value=page(1, 1, ["2609.20001"])):
                bundle = harvest(config, ledger=ledger, run_id=run, client=client)
            self.assertEqual(bundle["inspire"]["newIds"], ["2609.20001"])
            self.assertEqual(bundle["candidates"][0]["arxivId"], "2609.20001")
            self.assertEqual(bundle["candidates"][0]["version"], 1)
            self.assertIsNone(ledger.get_cursor("search", inspire.SOURCE))
            with self.assertRaises(IncompleteRunError):
                ledger.complete_run(
                    run_id=run, coverage_start=window["start"], coverage_end=window["end"],
                    public_changes=0,
                )
            ledger.abort_run(run)
            self.assertIsNone(ledger.get_cursor("search", inspire.SOURCE))
