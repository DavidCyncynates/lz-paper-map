"""Bounded retries for idempotent public GETs, before parsing or saving evidence."""

from __future__ import annotations

import datetime as dt
import email.utils
import errno
import http.client
import socket
import time
import urllib.error
from typing import Any, Callable, TypeVar


_T = TypeVar("_T")
MAX_RETRIES = 5
MAX_RETRY_AFTER_SECONDS = 120
_RETRYABLE_STATUS = frozenset((408, 429, 500, 502, 503, 504))
_TRANSIENT_ERRNOS = frozenset((
    errno.ECONNRESET, errno.ECONNREFUSED, errno.ECONNABORTED, errno.ETIMEDOUT,
    errno.EPIPE, errno.ENETUNREACH, errno.EHOSTUNREACH,
))


def _retry_after(value: str, now: Callable[[], float]) -> float | None:
    """Never truncate a server's wait. Stop if it is invalid or too long."""
    value = value.strip()
    if value.isascii() and value.isdigit():
        seconds = float(value)
    else:
        try:
            date = email.utils.parsedate_to_datetime(value)
            if date.tzinfo is None:  # Obsolete asctime HTTP dates are UTC.
                date = date.replace(tzinfo=dt.timezone.utc)
            seconds = max(0.0, date.timestamp() - now())
        except (ValueError, TypeError, OverflowError, OSError):
            return None
    return seconds if seconds <= MAX_RETRY_AFTER_SECONDS else None


def _transient(error: BaseException) -> bool:
    if isinstance(error, urllib.error.URLError):
        error = error.reason
    if isinstance(error, socket.gaierror):
        return error.errno == socket.EAI_AGAIN
    return isinstance(error, (
        http.client.IncompleteRead, TimeoutError, socket.timeout, ConnectionError,
    )) or (isinstance(error, OSError) and error.errno in _TRANSIENT_ERRNOS)


def retry_get(
    fetch_once: Callable[[], _T],
    *,
    retries: int = 3,
    sleep: Callable[[float], None] = time.sleep,
    now: Callable[[], float] = time.time,
    on_retry: Callable[[], None] | None = None,
) -> _T:
    """Attempt one GET plus bounded retries. Each attempt must obey host pacing."""
    if type(retries) is not int or not 0 <= retries <= MAX_RETRIES:
        raise ValueError(f"retries must be between 0 and {MAX_RETRIES}")
    for attempt in range(retries + 1):
        delay = 2.0 ** attempt
        try:
            return fetch_once()
        except urllib.error.HTTPError as error:
            if error.fp is not None:
                error.close()
            if error.code not in _RETRYABLE_STATUS or attempt == retries:
                raise
            headers = error.headers or {}
            value = headers.get("Retry-After", headers.get("retry-after"))
            if value is not None:
                requested = _retry_after(value, now)
                if requested is None:
                    raise
                delay = max(delay, requested)
        except (OSError, http.client.IncompleteRead) as error:
            if attempt == retries or not _transient(error):
                raise
        if on_retry is not None:
            on_retry()
        sleep(delay)
    raise AssertionError("unreachable retry loop")


def read_bounded(response: Any, max_response_bytes: int) -> bytes:
    """An amount-limited HTTP read can return a short body without raising."""
    if max_response_bytes < 1:
        raise ValueError("response size limit must be positive")
    headers = response.headers
    length = headers.get("Content-Length", headers.get("content-length"))
    expected = None
    if length is not None:
        length = length.strip()
        if not length.isascii() or not length.isdigit():
            raise ValueError("invalid Content-Length")
        expected = int(length)
        if expected > max_response_bytes:
            raise ValueError("response exceeds size limit")
    body = response.read(max_response_bytes + 1)
    if len(body) > max_response_bytes:
        raise ValueError("response exceeds size limit")
    if expected is not None:
        if len(body) < expected:
            raise http.client.IncompleteRead(body, expected - len(body))
        if len(body) > expected:
            raise ValueError("response exceeds declared Content-Length")
    return body
