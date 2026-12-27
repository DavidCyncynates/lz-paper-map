"""Network-free tests for both collectors' GET policy and arXiv cache behavior."""

from __future__ import annotations

import email.utils
import http.client
import io
import socket
import ssl
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest.mock import Mock

from scripts.maintenance.harvest import CachedHttpClient, HarvestError
from scripts.maintenance.retry import MAX_RETRIES, read_bounded, retry_get


URL = "https://arxiv.org/list/hep-ph/recent"


def http_error(code, retry_after=None):
    headers = {} if retry_after is None else {"Retry-After": retry_after}
    return urllib.error.HTTPError(URL, code, "fixture", headers, None)


class Response(io.BytesIO):
    def __init__(self, body, length=None):
        super().__init__(body)
        self.headers = {"Content-Type": "text/html", "ETag": '"v1"'}
        if length is not None:
            self.headers["Content-Length"] = str(length)

    def geturl(self):
        return URL


class RetryTests(unittest.TestCase):
    def test_transient_http_and_transport_failures(self):
        failures = [http_error(code) for code in (408, 429, 500, 502, 503, 504)]
        failures.extend([
            TimeoutError(),
            urllib.error.URLError(socket.timeout()),
            urllib.error.URLError(socket.gaierror(socket.EAI_AGAIN, "try again")),
            ConnectionResetError(),
            http.client.RemoteDisconnected(),
            http.client.IncompleteRead(b"first half"),
        ])
        for error in failures:
            with self.subTest(error=repr(error)):
                get = Mock(side_effect=[error, b"complete"])
                waits = []
                self.assertEqual(retry_get(get, sleep=waits.append), b"complete")
                self.assertEqual(waits, [1])

    def test_non_transient_errors_are_not_retried(self):
        failures = [http_error(code) for code in (304, 400, 401, 403, 404, 501)]
        failures.extend([
            urllib.error.URLError(ssl.SSLCertVerificationError("bad certificate")),
            urllib.error.URLError(socket.gaierror(socket.EAI_NONAME, "invalid host")),
            PermissionError(),
            ValueError("malformed response"),
            HarvestError("page totals disagree"),
        ])
        for error in failures:
            with self.subTest(error=repr(error)):
                get = Mock(side_effect=error)
                with self.assertRaises(type(error)) as caught:
                    retry_get(get, sleep=lambda _: self.fail("unexpected retry"))
                self.assertIs(caught.exception, error)
                self.assertEqual(get.call_count, 1)

    def test_retry_after_seconds_and_dates_respect_backoff(self):
        now = 1_800_000_000
        for value, expected in [
            ("43", 43),
            ("0", 1),
            (email.utils.formatdate(now + 27, usegmt=True), 27),
            (email.utils.formatdate(now - 2, usegmt=True), 1),
        ]:
            with self.subTest(value=value):
                get = Mock(side_effect=[http_error(429, value), "ok"])
                waits = []
                self.assertEqual(retry_get(get, sleep=waits.append, now=lambda: now), "ok")
                self.assertEqual(waits, [expected])

    def test_long_or_malformed_retry_after_stops_without_early_retry(self):
        now = 1_800_000_000
        for value in ["121", email.utils.formatdate(now + 121, usegmt=True), "invalid"]:
            with self.subTest(value=value):
                get = Mock(side_effect=http_error(503, value))
                with self.assertRaises(urllib.error.HTTPError):
                    retry_get(get, sleep=lambda _: self.fail("unexpected wait"), now=lambda: now)
                self.assertEqual(get.call_count, 1)

    def test_retry_budget_and_cap(self):
        for retries in (0, 3, MAX_RETRIES):
            get = Mock(side_effect=TimeoutError())
            waits = []
            with self.assertRaises(TimeoutError):
                retry_get(get, retries=retries, sleep=waits.append)
            self.assertEqual(waits, [2 ** n for n in range(retries)])
            self.assertEqual(get.call_count, retries + 1)
        for retries in (-1, MAX_RETRIES + 1):
            with self.assertRaises(ValueError):
                retry_get(lambda: self.fail("unexpected fetch"), retries=retries)

    def test_body_limits_and_lengths(self):
        for body, length in [(b"abc", 2), (b"ab", "bad"), (b"abcd", None), (b"", 4)]:
            with self.subTest(length=length), self.assertRaises(ValueError):
                read_bounded(Response(body, length), 3)
        self.assertEqual(read_bounded(Response(b"abc", 3), 3), b"abc")

    def test_arxiv_partial_body_retry_obeys_pacing_and_caches_only_success(self):
        clock = [0.0]
        starts = []
        replies = iter([Response(b"abc", 6), Response(b"abcdef", 6)])

        def sleep(seconds):
            clock[0] += seconds

        def opener(request, timeout):
            starts.append(clock[0])
            return next(replies)

        with tempfile.TemporaryDirectory() as cache:
            client = CachedHttpClient(cache, opener=opener, sleep=sleep, clock=lambda: clock[0])
            self.assertEqual(client.fetch(URL).body, b"abcdef")
            self.assertEqual(client.fetch(URL).cache_status, "memory")
            self.assertEqual(starts, [0, 3])
            self.assertEqual(client.metrics.network_requests, 2)
            self.assertEqual(client.metrics.retries, 1)
            self.assertEqual(client.metrics.bytes_downloaded, 6)
            self.assertEqual(next(Path(cache).glob("*.html")).read_bytes(), b"abcdef")

    def test_arxiv_exhausted_attempts_leave_no_cache(self):
        opener = Mock(side_effect=lambda *args, **kwargs: Response(b"abc", 10))
        with tempfile.TemporaryDirectory() as cache:
            client = CachedHttpClient(cache, retries=1, delay_seconds=0, opener=opener, sleep=Mock())
            with self.assertRaisesRegex(HarvestError, "IncompleteRead"):
                client.fetch(URL)
            self.assertEqual(client.metrics.retries, 1)
            self.assertEqual(client.metrics.network_requests, 2)
            self.assertEqual(list(Path(cache).iterdir()), [])
