"""Discover candidates citing the LZ record. Only arXiv supplies paper evidence."""

from __future__ import annotations

import http.client
import json
import time
import urllib.parse
import urllib.request
from typing import Any

from .ledger import normalize_arxiv_id, sha256_json
from .retry import read_bounded, retry_get


SOURCE = "inspire:refersto:3199115"
ENDPOINT = "https://inspirehep.net/api/literature"
PAGE_SIZE = 100
MAX_PAGES = 20


def page_url(page: int) -> str:
    return ENDPOINT + "?" + urllib.parse.urlencode({
        "q": "refersto:recid:3199115", "sort": "mostrecent",
        "size": PAGE_SIZE, "page": page, "fields": "arxiv_eprints",
    })


def _check_url(url: str, page: int) -> None:
    # Compare identity, never follow links supplied in search results.
    if not isinstance(url, str):
        raise ValueError("missing INSPIRE page link")
    parsed = urllib.parse.urlsplit(url)
    expected = urllib.parse.urlsplit(page_url(page))
    if (
        parsed.scheme != expected.scheme or parsed.netloc != expected.netloc
        or parsed.path.rstrip("/") != expected.path or parsed.fragment
        or urllib.parse.parse_qs(parsed.query, keep_blank_values=True)
        != urllib.parse.parse_qs(expected.query)
    ):
        raise ValueError(f"INSPIRE response does not match the requested search page {page}")


def _fetch_page(page: int, user_agent: str, retries: int) -> dict[str, Any]:
    request = urllib.request.Request(
        page_url(page), headers={"Accept": "application/json", "User-Agent": user_agent}
    )

    def fetch_once() -> bytes:
        with urllib.request.urlopen(request, timeout=30) as response:
            _check_url(response.geturl(), page)
            if response.status != 200 or response.headers.get_content_type() != "application/json":
                raise ValueError("expected a complete JSON response from INSPIRE")
            return read_bounded(response, 2_000_000)

    try:
        return json.loads(retry_get(fetch_once, retries=retries))
    except (OSError, http.client.IncompleteRead, ValueError) as error:
        raise ValueError(f"INSPIRE page {page} failed: {error}") from error


def discover(frontier: tuple[str, ...], *, user_agent: str, retries: int = 3) -> dict[str, Any]:
    """Validate full pages up to a saved arXiv ID, or exhaust the first scan."""
    prior = set(frontier)
    seen_records: set[str] = set()
    ordered: dict[str, int] = {}
    pages = []
    total = None
    reached = None
    for page in range(1, MAX_PAGES + 1):
        if page > 1:
            time.sleep(1)
        data = _fetch_page(page, user_agent, retries)
        if not isinstance(data, dict) or not isinstance(data.get("hits"), dict):
            raise ValueError("missing INSPIRE results")
        hits = data["hits"]
        count, rows = hits.get("total"), hits.get("hits")
        if type(count) is not int or count <= 0 or (total is not None and count != total):
            raise ValueError("invalid or changing INSPIRE total")
        total = count
        offset = (page - 1) * PAGE_SIZE
        if not isinstance(rows, list) or len(rows) != min(PAGE_SIZE, total - offset):
            raise ValueError(f"incomplete INSPIRE page {page}")
        links = data.get("links")
        if not isinstance(links, dict):
            raise ValueError("missing INSPIRE pagination")
        _check_url(links.get("self"), page)
        more = offset + len(rows) < total
        if more:
            _check_url(links.get("next"), page + 1)
        elif links.get("next"):
            raise ValueError("unexpected next INSPIRE page")

        for rank, row in enumerate(rows, offset + 1):
            if not isinstance(row, dict) or not isinstance(row.get("metadata"), dict):
                raise ValueError(f"invalid INSPIRE result at rank {rank}")
            record = str(row.get("id"))
            metadata = row["metadata"]
            if not record.isdecimal() or str(metadata.get("control_number")) != record:
                raise ValueError(f"missing or mismatched INSPIRE record at rank {rank}")
            if record in seen_records:
                raise ValueError(f"repeated INSPIRE record {record}")
            seen_records.add(record)
            # Journal-only results count toward pagination but have no arXiv ID.
            eprints = metadata.get("arxiv_eprints", [])
            if not isinstance(eprints, list):
                raise ValueError(f"invalid INSPIRE arXiv metadata at rank {rank}")
            for item in eprints:
                if not isinstance(item, dict) or not isinstance(item.get("value"), str):
                    raise ValueError(f"invalid INSPIRE arXiv ID at rank {rank}")
                identifier, _ = normalize_arxiv_id(item["value"])
                ordered.setdefault(identifier, rank)
                if reached is None and identifier in prior:
                    reached = rank

        pages.append({"url": page_url(page), "count": len(rows), "sha256": sha256_json(rows)})
        if not more or (reached is not None and len(ordered) >= 10):
            break
    else:
        raise ValueError("INSPIRE page limit reached before coverage was proved")
    if prior and reached is None:
        raise ValueError("INSPIRE results did not reach the committed frontier")
    if not ordered:
        raise ValueError("no arXiv identifiers in INSPIRE results")
    return {
        "total": total, "pageSize": PAGE_SIZE, "pages": pages,
        "frontierReachedAtRank": reached,
        "newIds": [key for key, rank in ordered.items()
                   if key not in prior and (reached is None or rank <= reached)],
        "nextFrontier": list(ordered)[:10],
    }
