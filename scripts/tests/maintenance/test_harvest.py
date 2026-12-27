from __future__ import annotations

import json
import tempfile
import unittest
import urllib.error
from pathlib import Path

from scripts.maintenance.harvest import (
    CachedHttpClient,
    HarvestConfig,
    HarvestError,
    ParseError,
    _author_catchup_search_url,
    _author_search_url,
    harvest,
    parse_abstract_page,
    parse_listing_page,
    parse_search_page,
    split_at_frontier,
)
from scripts.maintenance.ledger import Ledger


FIXTURES = Path(__file__).resolve().parent
LISTING_URL = "https://arxiv.org/list/hep-ph/new?skip=0&show=2000"
SEARCH_URL = (
    "https://arxiv.org/search/?query=LZ&searchtype=all&abstracts=show"
    "&order=-announced_date_first&size=50"
)


def fixture(name: str) -> str:
    return (FIXTURES / name).read_text(encoding="utf-8")


class FakeResponse:
    def __init__(self, url: str, body: bytes, headers: dict[str, str] | None = None):
        self._url = url
        self._body = body
        self.headers = headers or {
            "Content-Type": "text/html; charset=utf-8",
            "ETag": '"fixture-etag"',
            "Last-Modified": "Wed, 30 Sep 2026 10:00:00 GMT",
        }

    def __enter__(self) -> "FakeResponse":
        return self

    def __exit__(self, *_args: object) -> None:
        return None

    def geturl(self) -> str:
        return self._url

    def read(self, amount: int = -1) -> bytes:
        return self._body if amount < 0 else self._body[:amount]


class MappingOpener:
    def __init__(self, pages: dict[str, bytes]):
        self.pages = pages
        self.requests = []

    def __call__(self, request, timeout: float):
        self.requests.append((request, timeout))
        if request.full_url not in self.pages:
            raise AssertionError(f"unexpected fixture request: {request.full_url}")
        return FakeResponse(request.full_url, self.pages[request.full_url])


class ParserTests(unittest.TestCase):
    def test_listing_backfill_requires_exact_category_and_date_query(self) -> None:
        url = (
            "https://arxiv.org/search/advanced?advanced=&terms-0-operator=AND"
            "&terms-0-term=astro-ph.CO&terms-0-field=cross_list_category"
            "&classification-include_cross_list=include&date-filter_by=date_range"
            "&date-from_date=2026-11-07&date-to_date=2026-11-16"
            "&date-date_type=submitted_date&abstracts=hide&size=200"
            "&order=-announced_date_first"
        )
        config = HarvestConfig.from_json(
            {
                "listingBackfills": [
                    {
                        "name": "astro-ph.CO:backfill",
                        "url": url,
                        "category": "astro-ph.CO",
                        "coverageStart": "2026-11-07",
                        "coverageEnd": "2026-11-16",
                    }
                ]
            }
        )
        self.assertEqual(config.listing_backfills[0].coverage_start, "2026-11-07")

        with self.assertRaisesRegex(ValueError, "date-to_date"):
            HarvestConfig.from_json(
                {
                    "listingBackfills": [
                        {
                            "name": "astro-ph.CO:backfill",
                            "url": url,
                            "category": "astro-ph.CO",
                            "coverageStart": "2026-11-07",
                            "coverageEnd": "2026-11-17",
                        }
                    ]
                }
            )

        with self.assertRaisesRegex(ValueError, "unsupported query parameters"):
            HarvestConfig.from_json(
                {
                    "listingBackfills": [
                        {
                            "name": "astro-ph.CO:backfill",
                            "url": url + "&start=200",
                            "category": "astro-ph.CO",
                            "coverageStart": "2026-11-07",
                            "coverageEnd": "2026-11-16",
                        }
                    ]
                }
            )

    def test_complete_new_listing_is_split_into_immutable_sections(self) -> None:
        batches = parse_listing_page(
            fixture("harvest_listing_complete.html"), source="hep-ph:new"
        )
        self.assertEqual([batch.batch_key for batch in batches], [
            "2026-09-30:new",
            "2026-09-30:replacement",
        ])
        self.assertEqual(batches[0].ids, ("2609.20001", "2609.20002"))
        self.assertEqual(batches[1].ids, ("2609.10001",))

    def test_search_does_not_treat_dois_and_comment_links_as_papers(self) -> None:
        html = """<h1>Showing 1–1 of 1 results</h1>
        <li class="arxiv-result"><a href="https://arxiv.org/abs/2612.24755">Paper</a>
          <a href="https://doi.org/10.1051/epn/2026411">Journal</a>
          <a href="/abs/2501.99999">Related article</a></li>"""
        self.assertEqual(parse_search_page(html, url=SEARCH_URL).ids, ("2612.24755",))
        with self.assertRaises(ParseError):
            parse_search_page(html + '<li class="arxiv-result"></li>', url=SEARCH_URL)

    def test_listing_ignores_arxiv_links_inside_entry_metadata(self) -> None:
        batches = parse_listing_page(
            fixture("harvest_listing_complete.html"), source="hep-ph:new"
        )
        listed_ids = {identifier for batch in batches for identifier in batch.ids}
        self.assertNotIn("2501.99999", listed_ids)

    def test_recent_listing_creates_one_batch_per_date(self) -> None:
        batches = parse_listing_page(
            fixture("harvest_recent_complete.html"), source="hep-ph:recent"
        )
        self.assertEqual([batch.batch_key for batch in batches], [
            "2026-09-29:recent",
            "2026-09-30:recent",
        ])
        self.assertEqual(batches[1].ids, ("2609.20002", "2609.20001"))

    def test_partial_listing_fails_closed(self) -> None:
        with self.assertRaisesRegex(ParseError, "partial"):
            parse_listing_page(
                fixture("harvest_listing_incomplete.html"), source="hep-ph:new"
            )

    def test_zero_entry_listing_preserves_dated_coverage_evidence(self) -> None:
        batches = parse_listing_page(
            fixture("harvest_listing_zero.html"), source="hep-ex:new"
        )
        self.assertEqual(len(batches), 1)
        self.assertEqual(batches[0].batch_key, "2026-09-30:new")
        self.assertEqual(batches[0].ids, ())

    def test_abstract_page_has_canonical_version_history(self) -> None:
        metadata = parse_abstract_page(
            fixture("harvest_abstract_v2.html"), expected_id="2609.10001"
        )
        self.assertEqual(metadata["version"], 2)
        self.assertEqual(metadata["submitted"], "2026-09-15")
        self.assertEqual(metadata["updated"], "2026-09-29")
        self.assertEqual(metadata["authors"], ["Ada Example", "Benoit Example"])
        self.assertEqual([item["version"] for item in metadata["history"]], [1, 2])

    def test_abstract_identity_mismatch_fails_closed(self) -> None:
        with self.assertRaisesRegex(ParseError, "identity mismatch"):
            parse_abstract_page(
                fixture("harvest_abstract_v2.html"), expected_id="2609.99999"
            )

    def test_search_stops_at_first_frontier_id(self) -> None:
        page = parse_search_page(fixture("harvest_search_page.html"), url=SEARCH_URL)
        new_ids, reached = split_at_frontier(page.ids, ["2609.10001"])
        self.assertEqual(new_ids, ["2609.20001"])
        self.assertTrue(reached)
        self.assertIsNotNone(page.next_url)

    def test_advanced_search_parses_showing_range_total(self) -> None:
        advanced = fixture("harvest_search_page.html").replace(
            "3 results for: LZ excess", "Showing 1&ndash;3 of 3 results"
        )
        page = parse_search_page(advanced, url=SEARCH_URL)
        self.assertEqual(page.total_results, 3)

    def test_exact_id_search_accepts_verified_abstract_redirect(self) -> None:
        exact_url = SEARCH_URL.replace("query=LZ", "query=2609.10001")
        page = parse_search_page(fixture("harvest_abstract_v2.html"), url=exact_url)
        self.assertEqual(page.ids, ("2609.10001",))
        self.assertIsNone(page.next_url)
        self.assertEqual(page.total_results, 1)

    def test_exact_id_search_rejects_mismatched_abstract_redirect(self) -> None:
        exact_url = SEARCH_URL.replace("query=LZ", "query=2609.99999")
        with self.assertRaisesRegex(ParseError, "identity mismatch"):
            parse_search_page(fixture("harvest_abstract_v2.html"), url=exact_url)

    def test_malformed_search_fails_closed(self) -> None:
        with self.assertRaises(ParseError):
            parse_search_page(fixture("harvest_search_malformed.html"), url=SEARCH_URL)


class CacheTests(unittest.TestCase):
    def test_conditional_request_reuses_verified_body(self) -> None:
        body = fixture("harvest_listing_complete.html").encode()
        with tempfile.TemporaryDirectory() as temporary:
            first_opener = MappingOpener({LISTING_URL: body})
            first = CachedHttpClient(
                temporary, delay_seconds=0, opener=first_opener, sleep=lambda _seconds: None
            )
            downloaded = first.fetch(LISTING_URL)
            self.assertEqual(downloaded.cache_status, "network")

            requests = []

            def not_modified(request, timeout: float):
                requests.append(request)
                raise urllib.error.HTTPError(
                    request.full_url,
                    304,
                    "Not Modified",
                    {"ETag": '"fixture-etag"'},
                    None,
                )

            second = CachedHttpClient(
                temporary, delay_seconds=0, opener=not_modified, sleep=lambda _seconds: None
            )
            reused = second.fetch(LISTING_URL)
            self.assertEqual(reused.body, body)
            self.assertEqual(reused.cache_status, "not_modified")
            self.assertEqual(second.metrics.not_modified_hits, 1)
            self.assertEqual(requests[0].get_header("If-none-match"), '"fixture-etag"')

    def test_non_html_response_is_rejected(self) -> None:
        def opener(request, timeout: float):
            return FakeResponse(
                request.full_url,
                b"not html",
                {"Content-Type": "application/json"},
            )

        with tempfile.TemporaryDirectory() as temporary:
            client = CachedHttpClient(
                temporary, delay_seconds=0, opener=opener, sleep=lambda _seconds: None
            )
            with self.assertRaisesRegex(HarvestError, "text/html"):
                client.fetch(LISTING_URL)


class IntegrationTests(unittest.TestCase):
    def test_later_author_shard_exhaustively_catches_up_before_frontier(self) -> None:
        ada_url = _author_search_url("Ada Example")
        catchup_url = _author_catchup_search_url(
            "Benoit Example", "2026-09-28", "2026-10-01"
        )
        catchup_page = b"""<!doctype html><html><body>
        <h1>Showing 1&ndash;1 of 1 results</h1>
        <ol><li class=\"arxiv-result\"><a href=\"/abs/2609.20001\">arXiv</a></li></ol>
        </body></html>"""
        initial_config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
            }
        )
        next_config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-01",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-30T09:46:25Z",
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper",
                                "authors": ["Ada Example", "Benoit Example"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                first_plan = ledger.plan(through="2026-09-30", author_limit=1)
                first = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors"),
                    coverage_start=first_plan["coverage"]["start"],
                    coverage_end=first_plan["coverage"]["end"],
                )
                first_bundle = harvest(
                    initial_config,
                    client=CachedHttpClient(
                        Path(temporary) / "cache-first",
                        delay_seconds=0,
                        opener=MappingOpener(
                            {ada_url: fixture("harvest_search_page.html").encode()}
                        ),
                        sleep=lambda _seconds: None,
                    ),
                    ledger=ledger,
                    run_id=first["runId"],
                )
                self.assertTrue(first_bundle["searches"][0]["bootstrapForward"])
                self.assertIsNone(first_bundle["searches"][0]["catchupWindow"])
                ledger.complete_run(
                    run_id=first["runId"],
                    coverage_start=first_plan["coverage"]["start"],
                    coverage_end=first_plan["coverage"]["end"],
                )

                second_plan = ledger.plan(through="2026-10-01", author_limit=1)
                self.assertEqual(
                    second_plan["authorsDue"][0]["displayName"], "Benoit Example"
                )
                second = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors"),
                    coverage_start=second_plan["coverage"]["start"],
                    coverage_end=second_plan["coverage"]["end"],
                )
                second_bundle = harvest(
                    next_config,
                    client=CachedHttpClient(
                        Path(temporary) / "cache-second",
                        delay_seconds=0,
                        opener=MappingOpener(
                            {
                                catchup_url: catchup_page,
                                "https://arxiv.org/abs/2609.20001": fixture(
                                    "harvest_abstract_v1.html"
                                ).encode(),
                            }
                        ),
                        sleep=lambda _seconds: None,
                    ),
                    ledger=ledger,
                    run_id=second["runId"],
                )
                search = second_bundle["searches"][0]
                self.assertFalse(search["bootstrapForward"])
                self.assertEqual(
                    search["catchupWindow"],
                    {"start": "2026-09-28", "end": "2026-10-01"},
                )
                self.assertEqual(second_bundle["candidateCount"], 1)
                self.assertEqual(
                    second_bundle["candidates"][0]["arxivId"], "2609.20001"
                )
                staged = ledger.connection.execute(
                    "SELECT value_json FROM author_cursor_updates WHERE run_id = ?",
                    (second["runId"],),
                ).fetchone()
                self.assertEqual(
                    json.loads(staged["value_json"]),
                    {
                        "coveredThrough": "2026-10-01",
                        "frontier": [],
                        "lastObserved": ["2609.20001"],
                        "mode": "date-window",
                    },
                )

    def test_author_search_override_scopes_ambiguous_name_with_evidence(self) -> None:
        catchup_url = _author_catchup_search_url(
            "Lei Wang", "2026-09-28", "2026-10-01", physics_archive="hep-ph"
        )
        zero_results = b"""<!doctype html><html><body>
        <h1>0 results for: Lei Wang</h1>
        </body></html>"""
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-01",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
                "authorSearchOverrides": [
                    {
                        "author": "Lei Wang",
                        "query": "Lei Wang",
                        "physicsArchive": "hep-ph",
                        "identityEvidence": {
                            "affiliation": "Yantai University",
                            "inspireAuthorId": "1122094",
                        },
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-30T09:46:25Z",
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper",
                                "authors": ["Lei Wang"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                plan = ledger.plan(through="2026-10-01", author_limit=1)
                run = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors"),
                    coverage_start=plan["coverage"]["start"],
                    coverage_end=plan["coverage"]["end"],
                )
                opener = MappingOpener({catchup_url: zero_results})
                bundle = harvest(
                    config,
                    client=CachedHttpClient(
                        Path(temporary) / "cache",
                        delay_seconds=0,
                        opener=opener,
                        sleep=lambda _seconds: None,
                    ),
                    ledger=ledger,
                    run_id=run["runId"],
                )
                self.assertEqual(opener.requests[0][0].full_url, catchup_url)
                self.assertEqual(
                    bundle["searches"][0]["authorSearchOverride"],
                    {
                        "query": "Lei Wang",
                        "physicsArchive": "hep-ph",
                        "identityEvidence": {
                            "affiliation": "Yantai University",
                            "inspireAuthorId": "1122094",
                        },
                    },
                )

    def test_new_author_catchup_must_exhaust_before_cursor_is_staged(self) -> None:
        catchup_url = _author_catchup_search_url(
            "Zed Newcomer", "2026-09-28", "2026-10-01"
        )
        incomplete_catchup = b"""<!doctype html><html><body>
        <h1>Showing 1&ndash;1 of 2 results</h1>
        <ol><li class=\"arxiv-result\"><a href=\"/abs/2609.20001\">arXiv</a></li></ol>
        </body></html>"""
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-01",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-30T09:46:25Z",
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper",
                                "authors": ["Ada Example"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                seed = ledger.start_run(kind="test", required_lanes=("setup",))
                ledger.stage_author_cursor(
                    run_id=seed["runId"],
                    author="Ada Example",
                    value={"frontier": ["2609.10001"]},
                )
                ledger.set_lane(seed["runId"], "setup", "completed")
                ledger.complete_run(
                    run_id=seed["runId"],
                    coverage_start="2026-09-30",
                    coverage_end="2026-09-30",
                )
                document = json.loads(landscape.read_text(encoding="utf-8"))
                document["papers"].append(
                    {
                        "id": "2609.20001",
                        "title": "Newly mapped paper",
                        "authors": ["Zed Newcomer"],
                        "published": "2026-09-30",
                        "updated": "2026-09-30",
                    }
                )
                landscape.write_text(json.dumps(document), encoding="utf-8")
                ledger.bootstrap_landscape(landscape)
                plan = ledger.plan(through="2026-10-01", author_limit=1)
                self.assertEqual(plan["authorsDue"][0]["displayName"], "Zed Newcomer")
                run = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors"),
                    coverage_start=plan["coverage"]["start"],
                    coverage_end=plan["coverage"]["end"],
                )
                with self.assertRaisesRegex(
                    HarvestError, "exhausted after 1 unique IDs, but the page states 2"
                ):
                    harvest(
                        config,
                        client=CachedHttpClient(
                            Path(temporary) / "cache",
                            delay_seconds=0,
                            opener=MappingOpener(
                                {
                                    catchup_url: incomplete_catchup,
                                }
                            ),
                            sleep=lambda _seconds: None,
                        ),
                        ledger=ledger,
                        run_id=run["runId"],
                    )
                staged = ledger.connection.execute(
                    "SELECT COUNT(*) FROM author_cursor_updates WHERE run_id = ?",
                    (run["runId"],),
                ).fetchone()[0]
                self.assertEqual(staged, 0)

    def test_date_window_author_cursor_advances_only_after_completion(self) -> None:
        catchup_url = _author_catchup_search_url(
            "Ada Example", "2026-09-29", "2026-10-02"
        )
        zero_results = b"""<!doctype html><html><body>
        <h1>0 results for: Ada Example</h1>
        </body></html>"""
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-02",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-30T09:46:25Z",
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper",
                                "authors": ["Ada Example"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                seed = ledger.start_run(kind="test", required_lanes=("setup",))
                ledger.stage_author_cursor(
                    run_id=seed["runId"],
                    author="Ada Example",
                    value={
                        "frontier": [],
                        "mode": "date-window",
                        "coveredThrough": "2026-10-01",
                        "lastObserved": [],
                    },
                )
                ledger.set_lane(seed["runId"], "setup", "completed")
                ledger.complete_run(
                    run_id=seed["runId"],
                    coverage_start="2026-09-29",
                    coverage_end="2026-10-01",
                )
                plan = ledger.plan(through="2026-10-02", author_limit=1)
                run = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors"),
                    coverage_start=plan["coverage"]["start"],
                    coverage_end=plan["coverage"]["end"],
                )
                bundle = harvest(
                    config,
                    client=CachedHttpClient(
                        Path(temporary) / "cache",
                        delay_seconds=0,
                        opener=MappingOpener({catchup_url: zero_results}),
                        sleep=lambda _seconds: None,
                    ),
                    ledger=ledger,
                    run_id=run["runId"],
                )
                self.assertEqual(
                    bundle["searches"][0]["catchupWindow"],
                    {"start": "2026-09-29", "end": "2026-10-02"},
                )
                self.assertEqual(
                    ledger.get_author_cursor("Ada Example")["coveredThrough"],
                    "2026-10-01",
                )
                staged = ledger.connection.execute(
                    "SELECT value_json FROM author_cursor_updates WHERE run_id = ?",
                    (run["runId"],),
                ).fetchone()
                self.assertEqual(
                    json.loads(staged["value_json"]),
                    {
                        "coveredThrough": "2026-10-02",
                        "frontier": [],
                        "lastObserved": [],
                        "mode": "date-window",
                    },
                )
                ledger.complete_run(
                    run_id=run["runId"],
                    coverage_start=plan["coverage"]["start"],
                    coverage_end=plan["coverage"]["end"],
                )
                self.assertEqual(
                    ledger.get_author_cursor("Ada Example")["coveredThrough"],
                    "2026-10-02",
                )

    def test_zero_entry_category_can_close_current_coverage(self) -> None:
        zero_url = "https://arxiv.org/list/hep-ex/new?skip=0&show=2000"
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "overlapDays": 0,
                "listings": [{"name": "hep-ex:new", "url": zero_url}],
                "searches": [],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener(
                    {zero_url: fixture("harvest_listing_zero.html").encode()}
                ),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                bundle = harvest(
                    config, client=client, ledger=ledger, run_id=run["runId"]
                )
                self.assertEqual(bundle["candidateCount"], 0)
                self.assertEqual(bundle["coverage"]["evidence"]["hep-ex"]["latest"], "2026-09-30")
                ledger.complete_run(
                    run_id=run["runId"],
                    coverage_start="2026-09-30",
                    coverage_end="2026-09-30",
                )

    def test_due_author_rotation_is_bounded_and_cursor_staged(self) -> None:
        author_url = _author_search_url("Ada Example")
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "listings": [],
                "searches": [],
                "includeDueAuthors": True,
                "authorLimit": 1,
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper",
                                "authors": ["Ada Example"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            pages = {
                author_url: fixture("harvest_search_page.html").encode(),
                "https://arxiv.org/abs/2609.20001": fixture(
                    "harvest_abstract_v1.html"
                ).encode(),
            }
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener(pages),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                bootstrap = ledger.start_run(kind="test", required_lanes=("setup",))
                ledger.stage_author_cursor(
                    run_id=bootstrap["runId"],
                    author="Ada Example",
                    value={"frontier": ["2609.10001"]},
                )
                ledger.set_lane(bootstrap["runId"], "setup", "completed")
                ledger.complete_run(
                    run_id=bootstrap["runId"],
                    coverage_start="2026-09-29",
                    coverage_end="2026-09-29",
                )
                run = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches", "authors")
                )
                bundle = harvest(
                    config, client=client, ledger=ledger, run_id=run["runId"]
                )
                self.assertEqual(bundle["candidateCount"], 1)
                self.assertEqual(bundle["searches"][0]["kind"], "author")
                staged = ledger.connection.execute(
                    "SELECT value_json FROM author_cursor_updates WHERE run_id = ?",
                    (run["runId"],),
                ).fetchone()
                self.assertEqual(json.loads(staged["value_json"])["frontier"][0], "2609.20001")
                candidate = bundle["candidates"][0]
                ledger.screen_paper(
                    run_id=run["runId"],
                    arxiv_id=candidate["arxivId"],
                    version=candidate["version"],
                    decision="excluded",
                    reason="fixture review",
                )
                ledger.complete_run(
                    run_id=run["runId"],
                    coverage_start="2026-09-30",
                    coverage_end="2026-09-30",
                )
                self.assertEqual(
                    ledger.get_author_cursor("Ada Example")["frontier"][0],
                    "2609.20001",
                )

    def test_broad_listing_is_evidence_not_an_unbounded_candidate_queue(self) -> None:
        listing = fixture("harvest_listing_complete.html").encode()
        config = HarvestConfig.from_json(
            {
                "listings": [{"name": "hep-ph:new", "url": LISTING_URL}],
                "searches": [],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            opener = MappingOpener({LISTING_URL: listing})
            client = CachedHttpClient(
                temporary, delay_seconds=0, opener=opener, sleep=lambda _seconds: None
            )
            bundle = harvest(config, client=client)
            self.assertEqual(bundle["candidateCount"], 0)
            self.assertEqual(len(opener.requests), 1)

    def test_known_replacement_is_hydrated_without_hydrating_new_listing(self) -> None:
        listing = fixture("harvest_listing_complete.html").encode()
        replacement_url = "https://arxiv.org/abs/2609.10001"
        config = HarvestConfig.from_json(
            {
                "listings": [{"name": "hep-ph:new", "url": LISTING_URL}],
                "searches": [],
                "knownVersions": {"2609.10001": 1},
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            opener = MappingOpener(
                {
                    LISTING_URL: listing,
                    replacement_url: fixture("harvest_abstract_v2.html").encode(),
                }
            )
            client = CachedHttpClient(
                temporary, delay_seconds=0, opener=opener, sleep=lambda _seconds: None
            )
            bundle = harvest(config, client=client)
            self.assertEqual(bundle["candidateCount"], 1)
            self.assertEqual(bundle["candidates"][0]["arxivId"], "2609.10001")
            self.assertEqual(bundle["candidates"][0]["version"], 2)

    def test_recent_overlap_hydrates_known_revision(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        recent = fixture("harvest_recent_complete.html").replace(
            "2609.20001", "2609.10001"
        )
        config = HarvestConfig.from_json(
            {
                "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                "searches": [],
                "knownVersions": {"2609.10001": 1},
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            opener = MappingOpener(
                {
                    recent_url: recent.encode(),
                    "https://arxiv.org/abs/2609.10001": fixture(
                        "harvest_abstract_v2.html"
                    ).encode(),
                }
            )
            client = CachedHttpClient(
                temporary,
                delay_seconds=0,
                opener=opener,
                sleep=lambda _seconds: None,
            )
            bundle = harvest(config, client=client)
            self.assertEqual(bundle["candidateCount"], 1)
            self.assertEqual(bundle["candidates"][0]["arxivId"], "2609.10001")
            self.assertIn(
                "known-listing:hep-ph:recent:recent",
                bundle["candidates"][0]["reasons"],
            )

    def test_harvest_records_delta_and_stages_cursors(self) -> None:
        listing = fixture("harvest_listing_complete.html").encode()
        search = fixture("harvest_search_page.html").encode()
        abstract_v1 = fixture("harvest_abstract_v1.html")
        abstract_pages = {
            "2609.10001": fixture("harvest_abstract_v2.html").encode(),
            "2609.20001": abstract_v1.encode(),
        }
        pages = {LISTING_URL: listing, SEARCH_URL: search}
        pages.update(
            {f"https://arxiv.org/abs/{identifier}": body for identifier, body in abstract_pages.items()}
        )
        config = HarvestConfig.from_json(
            {
                "schemaVersion": 1,
                "coverageThrough": "2026-09-30",
                "overlapDays": 0,
                "listings": [{"name": "hep-ph:new", "url": LISTING_URL}],
                "searches": [
                    {
                        "name": "all:LZ",
                        "url": SEARCH_URL,
                        "frontier": ["2609.00001"],
                        "maxPages": 1,
                    }
                ],
            }
        )

        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            cache = Path(temporary) / "cache"
            opener = MappingOpener(pages)
            client = CachedHttpClient(
                cache, delay_seconds=0, opener=opener, sleep=lambda _seconds: None
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                bundle = harvest(config, client=client, ledger=ledger, run_id=run["runId"])
                self.assertEqual(bundle["candidateCount"], 2)
                self.assertNotIn("ids", bundle["listings"][0]["batches"][0])
                self.assertIn("idsSha256", bundle["listings"][0]["batches"][0])
                self.assertNotIn("ids", bundle["searches"][0]["pages"][0])
                self.assertEqual(
                    [candidate["arxivId"] for candidate in bundle["candidates"]],
                    ["2609.10001", "2609.20001"],
                )
                cursor = ledger.connection.execute(
                    "SELECT value_json FROM cursor_updates WHERE run_id = ? AND cursor_key = ?",
                    (run["runId"], "all:LZ"),
                ).fetchone()
                self.assertIsNotNone(cursor)
                self.assertEqual(json.loads(cursor["value_json"])["frontier"][0], "2609.20001")
                for candidate in bundle["candidates"]:
                    ledger.screen_paper(
                        run_id=run["runId"],
                        arxiv_id=candidate["arxivId"],
                        version=candidate["version"],
                        decision="excluded",
                        reason="fixture review",
                    )
                complete = ledger.complete_run(
                    run_id=run["runId"],
                    coverage_start="2026-09-30",
                    coverage_end="2026-09-30",
                )
                self.assertEqual(complete["status"], "completed")

    def test_search_hit_hydrates_revision_of_an_already_known_id(self) -> None:
        revised_20001 = fixture("harvest_abstract_v2.html").replace(
            "2609.10001", "2609.20001"
        )
        config = HarvestConfig.from_json(
            {
                "listings": [],
                "knownVersions": {"2609.20001": 1, "2609.10001": 2},
                "searches": [
                    {
                        "name": "all:LZ",
                        "url": SEARCH_URL,
                        "frontier": ["2609.00001"],
                        "maxPages": 1,
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            opener = MappingOpener(
                {
                    SEARCH_URL: fixture("harvest_search_page.html").encode(),
                    "https://arxiv.org/abs/2609.20001": revised_20001.encode(),
                    "https://arxiv.org/abs/2609.10001": fixture(
                        "harvest_abstract_v2.html"
                    ).encode(),
                }
            )
            client = CachedHttpClient(
                temporary,
                delay_seconds=0,
                opener=opener,
                sleep=lambda _seconds: None,
            )
            bundle = harvest(config, client=client)
            self.assertEqual(bundle["candidateCount"], 1)
            self.assertEqual(bundle["candidates"][0]["arxivId"], "2609.20001")
            self.assertEqual(bundle["candidates"][0]["version"], 2)

    def test_listing_retention_gap_fails_before_coverage_advances(self) -> None:
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "overlapDays": 2,
                "listings": [
                    {
                        "name": "hep-ph:recent",
                        "url": "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000",
                    }
                ],
                "searches": [],
            }
        )
        recent_url = config.listings[0].url
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-20T11:00:00Z",
                        "papers": [],
                    }
                ),
                encoding="utf-8",
            )
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener(
                    {recent_url: fixture("harvest_recent_complete.html").encode()}
                ),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                with self.assertRaisesRegex(HarvestError, "manual backfill"):
                    harvest(config, client=client, ledger=ledger, run_id=run["runId"])
                lanes = ledger.connection.execute(
                    "SELECT COUNT(*) FROM run_lanes WHERE run_id = ?", (run["runId"],)
                ).fetchone()[0]
                self.assertEqual(lanes, 0)

    def test_exhaustive_listing_backfill_closes_retention_gap_without_discovery(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.set_metadata(
                    "last_completed_coverage",
                    {
                        "coverageStart": "2026-09-27",
                        "coverageEnd": "2026-09-28",
                    },
                )
                plan = ledger.plan(through="2026-09-30", overlap_days=2)
                self.assertEqual(
                    plan["coverage"],
                    {"start": "2026-09-26", "end": "2026-09-30"},
                )
                backfill_url = (
                    "https://arxiv.org/search/advanced?advanced="
                    "&terms-0-operator=AND&terms-0-term=hep-ph"
                    "&terms-0-field=cross_list_category"
                    "&classification-include_cross_list=include"
                    "&date-filter_by=date_range&date-from_date=2026-09-26"
                    "&date-to_date=2026-09-28&date-date_type=submitted_date"
                    "&abstracts=hide&size=200&order=-announced_date_first"
                )
                config = HarvestConfig.from_json(
                    {
                        "coverageThrough": "2026-09-30",
                        "overlapDays": 2,
                        "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                        "listingBackfills": [
                            {
                                "name": "hep-ph:backfill:2026-09-26..2026-09-28",
                                "url": backfill_url,
                                "category": "hep-ph",
                                "coverageStart": "2026-09-26",
                                "coverageEnd": "2026-09-28",
                            }
                        ],
                        "searches": [],
                    }
                )
                run = ledger.start_run(
                    kind="test",
                    required_lanes=("listings", "searches"),
                    coverage_start=plan["coverage"]["start"],
                    coverage_end=plan["coverage"]["end"],
                )
                zero_results = b"""<!doctype html><html><body>
                <h1>0 results for: hep-ph</h1>
                </body></html>"""
                bundle = harvest(
                    config,
                    client=CachedHttpClient(
                        Path(temporary) / "cache",
                        delay_seconds=0,
                        opener=MappingOpener(
                            {
                                recent_url: fixture("harvest_recent_complete.html").encode(),
                                backfill_url: zero_results,
                            }
                        ),
                        sleep=lambda _seconds: None,
                    ),
                    ledger=ledger,
                    run_id=run["runId"],
                )
                self.assertEqual(
                    bundle["coverage"]["evidence"]["hep-ph"],
                    {
                        "earliest": "2026-09-26",
                        "latest": "2026-09-30",
                        "modes": ["backfill", "recent"],
                        "sources": [
                            "hep-ph:backfill:2026-09-26..2026-09-28",
                            "hep-ph:recent",
                        ],
                    },
                )
                self.assertEqual(bundle["candidateCount"], 0)
                self.assertEqual(ledger.status()["counts"]["discoveries"], 0)

    def test_listing_that_has_not_reached_weekday_update_fails_closed(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-01",
                "overlapDays": 2,
                "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                "searches": [],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener(
                    {recent_url: fixture("harvest_recent_complete.html").encode()}
                ),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                with self.assertRaisesRegex(HarvestError, "expected arXiv announcement"):
                    harvest(config, client=client, ledger=ledger, run_id=run["runId"])

    def test_weekend_coverage_expects_friday(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        weekend_html = (
            fixture("harvest_recent_complete.html")
            .replace("Wed, 30 Sep 2026", "Fri, 2 Oct 2026")
            .replace("Tue, 29 Sep 2026", "Thu, 1 Oct 2026")
        )
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-10-03",
                "overlapDays": 2,
                "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                "searches": [],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener({recent_url: weekend_html.encode()}),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                bundle = harvest(
                    config, client=client, ledger=ledger, run_id=run["runId"]
                )
                self.assertEqual(
                    bundle["coverage"]["planned"]["expectedLatest"],
                    "2026-10-02",
                )

    def test_harvest_rejects_run_bound_coverage_that_skips_planned_day(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        shifted_html = (
            fixture("harvest_recent_complete.html")
            .replace("Wed, 30 Sep 2026", "Fri, 2 Oct 2026")
            .replace("Tue, 29 Sep 2026", "Thu, 1 Oct 2026")
        )
        config = HarvestConfig.from_json(
            {
                "overlapDays": 2,
                "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                "searches": [],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener({recent_url: shifted_html.encode()}),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                run = ledger.start_run(
                    required_lanes=("listings", "searches"),
                    coverage_start="2026-10-01",
                    coverage_end="2026-10-02",
                )
                with self.assertRaisesRegex(
                    HarvestError,
                    r"does not match the durable next coverage plan.*"
                    r"bound 2026-10-01\.\.2026-10-02.*"
                    r"expected 2026-09-30\.\.2026-10-02",
                ):
                    harvest(config, client=client, ledger=ledger, run_id=run["runId"])
                self.assertEqual(client.metrics.logical_requests, 0)

    def test_unchanged_date_batches_replay_when_surrounding_page_changes(self) -> None:
        recent_url = "https://arxiv.org/list/hep-ph/recent?skip=0&show=2000"
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "overlapDays": 1,
                "listings": [{"name": "hep-ph:recent", "url": recent_url}],
                "searches": [],
            }
        )
        original = fixture("harvest_recent_complete.html")
        changed_shell = original.replace("</body>", "<p>Changed site banner</p></body>")
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            with Ledger(state) as ledger:
                ledger.initialize()
                first_run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                first_client = CachedHttpClient(
                    Path(temporary) / "cache-one",
                    delay_seconds=0,
                    opener=MappingOpener({recent_url: original.encode()}),
                    sleep=lambda _seconds: None,
                )
                first = harvest(
                    config, client=first_client, ledger=ledger, run_id=first_run["runId"]
                )
                self.assertNotEqual(first["listings"][0]["contentSha256"], "")
                ledger.complete_run(
                    run_id=first_run["runId"],
                    coverage_start="2026-09-29",
                    coverage_end="2026-09-30",
                )

                second_run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                second_client = CachedHttpClient(
                    Path(temporary) / "cache-two",
                    delay_seconds=0,
                    opener=MappingOpener({recent_url: changed_shell.encode()}),
                    sleep=lambda _seconds: None,
                )
                second = harvest(
                    config, client=second_client, ledger=ledger, run_id=second_run["runId"]
                )
                self.assertNotEqual(
                    first["listings"][0]["contentSha256"],
                    second["listings"][0]["contentSha256"],
                )
                self.assertTrue(
                    all(batch["replayed"] for batch in second["listings"][0]["batches"])
                )
                ledger.complete_run(
                    run_id=second_run["runId"],
                    coverage_start="2026-09-29",
                    coverage_end="2026-09-30",
                )
                count = ledger.connection.execute(
                    "SELECT COUNT(*) FROM listing_batches"
                ).fetchone()[0]
                self.assertEqual(count, 2)

    def test_identical_search_page_replays_after_frontier_advances(self) -> None:
        search = fixture("harvest_search_page.html").encode()
        abstract_v1 = fixture("harvest_abstract_v1.html")
        pages = {
            SEARCH_URL: search,
            "https://arxiv.org/abs/2609.20001": abstract_v1.encode(),
            "https://arxiv.org/abs/2609.10001": fixture("harvest_abstract_v2.html").encode(),
        }
        config = HarvestConfig.from_json(
            {
                "listings": [],
                # A real query-local frontier is replayed after interruption.
                "searches": [
                    {
                        "name": "all:LZ",
                        "url": SEARCH_URL,
                        "maxPages": 1,
                        "frontier": ["2609.00001"],
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            cache = Path(temporary) / "cache"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "papers": [
                            {
                                "id": "2609.00001",
                                "title": "Frontier paper",
                                "authors": ["Frontier Author"],
                                "published": "2026-09-01",
                                "updated": "2026-09-01",
                            }
                        ]
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                first_run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                first_client = CachedHttpClient(
                    cache,
                    delay_seconds=0,
                    opener=MappingOpener(pages),
                    sleep=lambda _seconds: None,
                )
                first = harvest(
                    config,
                    client=first_client,
                    ledger=ledger,
                    run_id=first_run["runId"],
                )
                self.assertEqual(first["candidateCount"], 2)
                # Simulate an interruption after hydration but before review or
                # cursor promotion.  The next run must recover these candidates.
                ledger.abort_run(first_run["runId"], {"reason": "fixture interruption"})

                second_run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                second_client = CachedHttpClient(
                    cache,
                    delay_seconds=0,
                    cache_max_age_seconds=3600,
                    opener=MappingOpener({}),
                    sleep=lambda _seconds: None,
                )
                second = harvest(
                    config,
                    client=second_client,
                    ledger=ledger,
                    run_id=second_run["runId"],
                )
                self.assertEqual(second["candidateCount"], 2)
                self.assertEqual(
                    [candidate["arxivId"] for candidate in second["candidates"]],
                    ["2609.10001", "2609.20001"],
                )
                # Above-frontier known IDs are still version-checked, but the
                # recent verified abstract cache avoids network refetches.
                self.assertEqual(second_client.metrics.logical_requests, 3)
                self.assertEqual(second_client.metrics.network_requests, 0)
                for candidate in second["candidates"]:
                    ledger.screen_paper(
                        run_id=second_run["runId"],
                        arxiv_id=candidate["arxivId"],
                        version=candidate["version"],
                        decision="excluded",
                        reason="fixture review after resume",
                    )
                ledger.complete_run(
                    run_id=second_run["runId"],
                    coverage_start="2026-09-30",
                    coverage_end="2026-09-30",
                )
                count = ledger.connection.execute(
                    "SELECT COUNT(*) FROM listing_batches"
                ).fetchone()[0]
                self.assertEqual(count, 2)  # one page snapshot plus one first-run delta

    def test_current_legacy_scan_uses_forward_baseline_not_a_mapped_id(self) -> None:
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "listings": [],
                "searches": [{"name": "all:LZ", "url": SEARCH_URL, "maxPages": 1}],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-30T09:46:25Z",
                        "papers": [
                            {
                                "id": "2609.10001",
                                "title": "Mapped paper in the middle of the result page",
                                "authors": ["Ada Example"],
                                "published": "2026-09-15",
                                "updated": "2026-09-15",
                            }
                        ],
                    }
                ),
                encoding="utf-8",
            )
            client = CachedHttpClient(
                Path(temporary) / "cache",
                delay_seconds=0,
                opener=MappingOpener(
                    {SEARCH_URL: fixture("harvest_search_page.html").encode()}
                ),
                sleep=lambda _seconds: None,
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                bundle = harvest(
                    config, client=client, ledger=ledger, run_id=run["runId"]
                )
                self.assertEqual(bundle["candidateCount"], 0)
                self.assertTrue(bundle["searches"][0]["bootstrapForward"])
                self.assertEqual(bundle["searches"][0]["newIds"], [])
                staged = ledger.connection.execute(
                    "SELECT value_json FROM cursor_updates WHERE run_id = ? AND cursor_key = ?",
                    (run["runId"], "all:LZ"),
                ).fetchone()
                self.assertEqual(
                    json.loads(staged["value_json"])["frontier"],
                    ["2609.20001", "2609.10001", "2609.00001"],
                )

    def test_stale_legacy_scan_cannot_synthesize_a_search_frontier(self) -> None:
        config = HarvestConfig.from_json(
            {
                "coverageThrough": "2026-09-30",
                "listings": [],
                "searches": [{"name": "all:LZ", "url": SEARCH_URL}],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            state = Path(temporary) / "state.sqlite3"
            landscape = Path(temporary) / "landscape.json"
            landscape.write_text(
                json.dumps(
                    {
                        "lastSuccessfulScan": "2026-09-29T09:20:12Z",
                        "papers": [],
                    }
                ),
                encoding="utf-8",
            )
            with Ledger(state) as ledger:
                ledger.initialize()
                ledger.bootstrap_landscape(landscape)
                run = ledger.start_run(
                    kind="test", required_lanes=("listings", "searches")
                )
                client = CachedHttpClient(Path(temporary) / "cache", delay_seconds=0)
                with self.assertRaisesRegex(HarvestError, "same-announcement-date"):
                    harvest(
                        config, client=client, ledger=ledger, run_id=run["runId"]
                    )

    def test_candidate_limit_stops_before_any_abstract_fetch(self) -> None:
        config = HarvestConfig.from_json(
            {
                "reviewLimit": 1,
                "listings": [],
                "searches": [
                    {
                        "name": "all:LZ",
                        "url": SEARCH_URL,
                        "frontier": ["2609.00001"],
                        "maxPages": 1,
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            opener = MappingOpener(
                {SEARCH_URL: fixture("harvest_search_page.html").encode()}
            )
            client = CachedHttpClient(
                temporary,
                delay_seconds=0,
                opener=opener,
                sleep=lambda _seconds: None,
            )
            with self.assertRaisesRegex(HarvestError, "would exceed reviewLimit"):
                harvest(config, client=client)
            self.assertEqual(len(opener.requests), 1)

    def test_exhaustive_search_rejects_missing_rows_without_next_page(self) -> None:
        truncated = fixture("harvest_search_page.html").replace(
            "3 results for", "4 results for"
        ).replace(
            '<a class="pagination-next" href="/search/?query=LZ&amp;searchtype=all&amp;abstracts=show&amp;order=-announced_date_first&amp;size=50&amp;start=50">Next</a>',
            "",
        )
        config = HarvestConfig.from_json(
            {
                "listings": [],
                "searches": [
                    {
                        "name": "all:LZ",
                        "url": SEARCH_URL,
                        "maxPages": 1,
                        "exhaustive": True,
                    }
                ],
            }
        )
        with tempfile.TemporaryDirectory() as temporary:
            client = CachedHttpClient(
                temporary,
                delay_seconds=0,
                opener=MappingOpener({SEARCH_URL: truncated.encode()}),
                sleep=lambda _seconds: None,
            )
            with self.assertRaisesRegex(HarvestError, "states 4 results"):
                harvest(config, client=client)

    def test_standalone_search_without_frontier_is_rejected(self) -> None:
        config = HarvestConfig.from_json(
            {"searches": [{"name": "all:LZ", "url": SEARCH_URL}], "listings": []}
        )
        with tempfile.TemporaryDirectory() as temporary:
            client = CachedHttpClient(temporary, delay_seconds=0)
            with self.assertRaisesRegex(HarvestError, "needs a committed"):
                harvest(config, client=client)


if __name__ == "__main__":
    unittest.main()
