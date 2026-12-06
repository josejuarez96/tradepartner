"""Thin `httpx` client over SEC EDGAR.

Every function here returns a raw payload — parsed JSON, plain text (SGML
header, full-index text), or a path to a downloaded file — and does no
interpretation of it (spec "Raw payload" definition). Parsing lives in
`adapters/edgar.py` (T11); `edgartools` is used there only for cover-page
iXBRL, never here.

SEC requires every request to declare a `User-Agent` with a name and
contact ("Verify before the Phase 2 plan", ADR 0003) and rate-limits to
roughly `edgar.requests_per_second` (default 9) requests/second.
`_RateLimiter` enforces that floor between requests made through this
module's shared client (a simple token/timestamp limiter, `threading.Lock`
-guarded: it remembers the last request time and sleeps off the remainder
of the interval).

Retry policy (#554, research #572 pitfalls P1/P2/P10), decided in one
place, `_RetryPolicy`, which every request consults: `_execute_with_retry`
(`_get`, `fsn_validators`'s `HEAD`) and `_stream_to_with_headers`'s
streamed `GET`, each attempt and retry still behind `_RateLimiter`:
- **`429`/`500`/`502`/`503`/`504`, and a transport error** (a dropped connection, a timeout,
  or any other `httpx.TransportError`): capped exponential backoff,
  `edgar.retry_backoff_seconds * 2 ** attempt` up to
  `edgar.retry_backoff_cap_seconds`, up to `edgar.retry_max_attempts` tries
  in total. A `429` still there once those tries are used up is treated as
  SEC's rate-limit block (research #572 P2: SEC may signal it with a `429`
  too) and gets the `403` wait below (#761). A `429`/`503` response's own
  `Retry-After` is honoured instead of the computed backoff when the
  response sends one and it's a finite, non-negative number no larger
  than `edgar.max_retry_after_seconds` -- a response naming `nan`, `inf`,
  or an absurdly large value raises instead of sleeping for it.
- **`403`** (SEC uses it for its rate-limit block too, alongside the more
  standard `429`/`503`; the block lifts only once the request rate has
  stayed under the threshold for a while): one wait of
  `edgar.rate_limit_wait_seconds` (default 10 minutes), then one retry;
  a second `403` fails outright rather than waiting again. The block is
  remembered process-wide (`_RATE_LIMIT_BLOCK`, #761): once a block has
  been waited out and no request has succeeded since, a later request's
  `403` (or `429` past its backoff) fails at once instead of waiting
  another 10 minutes, so a block that persists (e.g. a refused
  `User-Agent`) costs one wait per run, not one per request. Any success
  clears it, except during the wait itself (#3205): while one request
  waits a block out, every other send, retries included, is refused as a
  `403` without being sent, and a success that lands then (a request sent
  before the block) clears nothing; the wait's end lifts that cooldown.
- **A corrupt or truncated bulk zip** (one that won't open, a member whose
  deflate data won't inflate or ends early, or `testzip()` naming a CRC
  mismatch): `_stream_to_with_headers` re-downloads it once more; a zip
  still corrupt after that raises `zipfile.BadZipFile`. Each download is
  checked in its temp file before it replaces the cached zip, so a corrupt
  one never overwrites the previous good copy (#761).
- **The nightly bulk zips** (`submissions.zip`, `companyfacts.zip`; #2594)
  are fetched with a conditional `GET`: the validators (`Last-Modified`,
  `ETag`) of the copy already cached are kept in a sidecar beside it
  (`_validators_path`, bound to the zip by its size and `st_mtime_ns`),
  sent as `If-Modified-Since` / `If-None-Match`, and a `304` keeps the
  cached zip untouched. A missing, unreadable or mismatched sidecar sends
  an unconditional `GET`, as before. The FSN and insider zips
  are not fetched this way: their callers `HEAD` first and compare against
  their own manifests.

Every public function takes an optional `client: httpx.Client` so tests
can inject an `httpx.MockTransport`-backed client without any real
network access (T2 review round 2, safety-reviewer MUST FIX); real
callers omit it and get the module's shared, lazily-built client.
"""

from __future__ import annotations

import fcntl
import gzip
import hashlib
import json
import math
import os
import re
import struct
import tempfile
import threading
import time
import zipfile
import zlib
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager, suppress
from contextvars import ContextVar
from dataclasses import dataclass
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from pathlib import Path
from typing import Any

import httpx
from pydantic import SecretStr

from tradepartner.adapters.daily_index import DAILY_FORM_NAME, DailyIndexFile
from tradepartner.config import Settings, get_settings

#: `429`/`503`: SEC's standard "back off" statuses, retried with capped
#: exponential backoff (see module docstring).
_TRANSIENT_STATUS_CODES = frozenset({429, 500, 502, 503, 504})
#: SEC's rate-limit block, which it also signals with a plain `403`: waited
#: out once (`edgar.rate_limit_wait_seconds`), never retried a second time.
_RATE_LIMIT_STATUS_CODE = 403
#: A `429` still returned once the backoff attempts are used up is SEC's
#: block too (research #572 P2), and is waited out like a `403` (#761).
_BLOCK_429_STATUS_CODE = 429
# `.fullmatch()`, so no anchors needed: a partial/embedded match (or a
# trailing-newline edge case `^...$` can admit) can never slip through.
_ACCESSION_PATTERN = re.compile(r"\d{10}-\d{2}-\d{6}")
# Characters SEC's own URLs and common filesystems treat specially and
# that have no business in a `primaryDocument`/downloaded filename.
_FORBIDDEN_FILENAME_CHARS = frozenset("?#\\")


class EdgarCredentialsError(RuntimeError):
    """Raised when `SEC_EDGAR_USER_AGENT` is not configured."""


class InvalidFilingReferenceError(ValueError):
    """Raised when an accession number or filename fails path-safety validation."""


class RetryAfterTooLargeError(RuntimeError):
    """Raised when a `Retry-After` response header exceeds `edgar.max_retry_after_seconds`."""


def _non_blank_secret(secret: SecretStr | None) -> str | None:
    """`secret`'s value, or `None` if it's unset or blank/whitespace-only.

    A `.env` line like `SEC_EDGAR_USER_AGENT=` sets the value to `""`,
    which is "configured" as far as `SecretStr | None` is concerned but not
    usable; treat it the same as missing (T2 review round 2,
    safety-reviewer).
    """
    if secret is None:
        return None
    value = secret.get_secret_value()
    return value if value.strip() else None


#: How many sends fell back to the in-process pace because the shared lock
#: file could not be opened or locked (#3544). A nonzero count means this
#: process may have overlapped another one's pace.
shared_limit_fallbacks = 0

_STAMP = struct.Struct("<d")
#: How many intervals a send polls for the shared flock before it falls back.
_LOCK_WAIT_INTERVALS = 10


def shared_lock_path(settings: Settings) -> Path | None:
    """The machine-wide pace lock file `settings` asks for, or `None` (off)."""
    edgar = settings.edgar
    return Path(edgar.rate_lock_path) if edgar.shared_rate_limit else None


class _RateLimiter:
    """Sleeps as needed so calls through it never run faster than a given interval.

    `threading.Lock`-guarded: the compute-sleep-update sequence is a single
    critical section, so two threads calling `wait()` concurrently can't
    both observe a stale `_last_request_monotonic` and skip the sleep
    (T2 review round 2, safety-reviewer SHOULD FIX). With a `lock_path`
    the pace is also shared across processes on this machine (#3544): inside
    the thread lock the call takes `flock(LOCK_EX)` on that file, which holds
    the last send time, so every process and worktree spaces its sends off
    the same stamp. Without one (or when the file cannot be used) the pace
    is this process's alone.
    """

    def __init__(self) -> None:
        self._last_request_monotonic: float | None = None
        self._lock = threading.Lock()

    def wait(self, min_interval_seconds: float, lock_path: Path | None = None) -> None:
        """Sleep off what is left of `min_interval_seconds` since the last
        call, never more than one interval: a stamp ahead of the clock
        (a clock that stepped back, or another caller's fake) waits one full
        interval, not the gap to the stamp (#3039: that gap, slept under the
        lock, hung every thread behind it). Never raises on a lock-file
        problem: it falls back to the in-process pace and counts it in
        `shared_limit_fallbacks`."""
        global shared_limit_fallbacks
        with self._lock:
            if lock_path is not None:
                try:
                    self._wait_shared(min_interval_seconds, lock_path)
                except OSError:
                    shared_limit_fallbacks += 1
                else:
                    return
            self._wait_local(min_interval_seconds)

    def _wait_local(self, min_interval_seconds: float) -> None:
        now = time.monotonic()
        if self._last_request_monotonic is not None:
            elapsed = now - self._last_request_monotonic
            remaining = min(min_interval_seconds - elapsed, min_interval_seconds)
            if remaining > 0:
                time.sleep(remaining)
        self._last_request_monotonic = time.monotonic()

    def _wait_shared(self, min_interval_seconds: float, lock_path: Path) -> None:
        """Sleep off the interval since the last send any process stamped in
        `lock_path`, then stamp this send. The flock is polled for at most
        `_LOCK_WAIT_INTERVALS` intervals, so a stopped holder (Ctrl-Z) cannot
        stall ingest unseen. Raises `OSError` if the file cannot be opened or
        locked in time (the caller falls back and counts it)."""
        lock_path.parent.mkdir(parents=True, exist_ok=True)
        fd = os.open(lock_path, os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)
        try:
            deadline = time.monotonic() + _LOCK_WAIT_INTERVALS * min_interval_seconds
            while True:
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= deadline:
                        raise
                    time.sleep(min(0.002, min_interval_seconds / 10))
            raw = os.pread(fd, _STAMP.size, 0)
            last: float | None = None
            if len(raw) == _STAMP.size:
                (stamp,) = _STAMP.unpack(raw)
                if math.isfinite(stamp):
                    last = stamp
            if last is not None:
                elapsed = time.time() - last
                remaining = min(min_interval_seconds - elapsed, min_interval_seconds)
                if remaining > 0:
                    time.sleep(remaining)
            os.pwrite(fd, _STAMP.pack(time.time()), 0)
        finally:
            os.close(fd)  # closing releases the flock
        self._last_request_monotonic = time.monotonic()


# Module-level and process-wide on purpose: the requests/second ceiling is
# SEC's limit on the whole client, not per function.
_LIMITER = _RateLimiter()

_client_lock = threading.Lock()
_shared_client: httpx.Client | None = None


def _default_client(timeout_seconds: float) -> httpx.Client:
    """The module's one shared `httpx.Client`, built lazily on first use.

    Built once per process and reused (connection pooling) rather than a
    fresh `httpx.Client`/`httpx.get` per call (T2 review round 2,
    safety-reviewer SHOULD FIX). `timeout_seconds` only takes effect on the
    very first call in a process; later calls with a different
    `edgar.request_timeout_seconds` keep using the client built for the
    first one. Tests that need a different transport (e.g.
    `httpx.MockTransport`) pass their own `client=` instead of relying on
    this singleton.
    """
    global _shared_client
    with _client_lock:
        if _shared_client is None:
            _shared_client = httpx.Client(timeout=timeout_seconds)
        return _shared_client


def _user_agent(settings: Settings) -> str:
    value = _non_blank_secret(settings.sec_edgar_user_agent)
    if value is None:
        raise EdgarCredentialsError(
            "SEC_EDGAR_USER_AGENT must be set (see .env.example): SEC requires a "
            "declared name and contact email on every request."
        )
    return value


def _retry_after_seconds(response: httpx.Response, settings: Settings) -> float | None:
    """`Retry-After`, parsed and validated, or `None` if the response sent
    none or it doesn't parse as a number (e.g. RFC 9110's HTTP-date form):
    the caller then falls back to its own computed backoff.

    Raises `RetryAfterTooLargeError` -- rather than returning it for the
    caller to sleep on -- if the header names a non-finite value
    (`nan`/`inf`; `math.isfinite`) or a finite one larger than
    `edgar.max_retry_after_seconds`: an SEC response is not a trustworthy
    source for "sleep for however long it says", and a value like `1e9`
    would otherwise hang this process for over 31 years.
    """
    retry_after = response.headers.get("Retry-After")
    if retry_after is None:
        return None

    try:
        seconds = float(retry_after)
    except ValueError:
        return None

    if not math.isfinite(seconds):
        raise RetryAfterTooLargeError(
            f"Retry-After={retry_after!r} is not a finite number of seconds"
        )
    if seconds > settings.edgar.max_retry_after_seconds:
        raise RetryAfterTooLargeError(
            f"Retry-After={seconds}s exceeds edgar.max_retry_after_seconds="
            f"{settings.edgar.max_retry_after_seconds}s"
        )
    return max(seconds, 0.0)


class _RateLimitBlock:
    """Process-wide memory of SEC's rate-limit block (#761): set when a
    request waits a block out, cleared by any successful response. While
    set, a block status fails at once rather than waiting again (module
    docstring). `threading.Lock`-guarded, like `_RateLimiter`.

    The wait itself is a cooldown (#3205): from `start_cooldown` to
    `end_cooldown` no request is sent (`_wait_to_send`, checked
    before every send), and a success that lands then (a request sent
    before the block) clears nothing; only the wait's end lifts the
    cooldown, and the waiting request's retry is the first send after it."""

    def __init__(self) -> None:
        self._waited_since_last_success = False
        # Waits in progress: two requests whose `403`s crossed may both wait,
        # and the cooldown lasts until the last of them ends.
        self._waits_running = 0
        self._lock = threading.Lock()

    def is_set(self) -> bool:
        with self._lock:
            return self._waited_since_last_success

    def set(self) -> None:
        with self._lock:
            self._waited_since_last_success = True

    def clear(self) -> None:
        """A success: the block is over, unless its wait is still running."""
        with self._lock:
            if self._waits_running == 0:
                self._waited_since_last_success = False

    def start_cooldown(self) -> None:
        with self._lock:
            self._waited_since_last_success = True
            self._waits_running += 1

    def end_cooldown(self) -> None:
        with self._lock:
            self._waits_running = max(self._waits_running - 1, 0)

    def in_cooldown(self) -> bool:
        with self._lock:
            return self._waits_running > 0


# Module-level and process-wide on purpose, like `_LIMITER`: SEC blocks the
# client, not one request.
_RATE_LIMIT_BLOCK = _RateLimitBlock()


class RateLimitRefusedError(httpx.HTTPStatusError):
    """`_wait_to_send`'s refusal (#3205): the request was NOT sent because
    another thread is waiting SEC's block out. An `httpx.HTTPStatusError`
    (a `403`), so every caller handles it as a block; a caller that runs its
    own fetch pool can tell it from a real `403` and ask again once the
    wait is over (#3931)."""


def _wait_to_send(
    min_interval_seconds: float, method: str, url: str, lock_path: Path | None = None
) -> None:
    """`_LIMITER`'s wait, then the block check every send makes (#3205): while
    another request waits SEC's block out, raise the block's `403` as an
    `httpx.HTTPStatusError` (every caller already handles it as a block)
    instead of sending. Checked after the limiter, so a send that queued
    there before the block began is refused too. `lock_path` is the shared
    cross-process pace file (`None`: this process's pace only, #3544)."""
    if lock_path is None:
        _LIMITER.wait(min_interval_seconds)
    else:
        _LIMITER.wait(min_interval_seconds, lock_path)
    if _RATE_LIMIT_BLOCK.in_cooldown():
        request = httpx.Request(method, url)
        raise RateLimitRefusedError(
            f"not sent: SEC's rate-limit block is being waited out ({method} {url})",
            request=request,
            response=httpx.Response(_RATE_LIMIT_STATUS_CODE, request=request),
        )


def rate_limit_blocked() -> bool:
    """Whether a rate-limit block's wait has not yet been followed by a
    success (#2932: a fetch pool's worker sends nothing while it is)."""
    return _RATE_LIMIT_BLOCK.is_set()


def _backoff_seconds(
    attempt_index: int, settings: Settings, response: httpx.Response | None
) -> float:
    """How long to sleep before the next attempt: `response`'s own
    `Retry-After` when it sends a usable one, else capped exponential
    backoff, `edgar.retry_backoff_seconds * 2 ** attempt_index` up to
    `edgar.retry_backoff_cap_seconds`. `response` is `None` for a transport
    error (a dropped connection, a timeout, ...), which never carries a
    `Retry-After`.
    """
    if response is not None:
        retry_after = _retry_after_seconds(response, settings)
        if retry_after is not None:
            return retry_after
    return min(
        settings.edgar.retry_backoff_seconds * (2.0**attempt_index),
        settings.edgar.retry_backoff_cap_seconds,
    )


_retry_observer: ContextVar[Callable[[], None] | None] = ContextVar(
    "edgar_retry_observer", default=None
)


@contextmanager
def observe_retries(observer: Callable[[], None]) -> Iterator[None]:
    """Count actual retry waits for one caller without changing the shared limiter."""
    token = _retry_observer.set(observer)
    try:
        yield
    finally:
        _retry_observer.reset(token)


class _RetryPolicy:
    """One request's retry state and decisions (see the module docstring),
    shared by `_execute_with_retry` and the streamed `GET` in
    `_stream_to_with_headers`, so both follow the same policy.

    `429`/`503` responses and transport errors share one attempt counter,
    capped at `edgar.retry_max_attempts`; a `403`, or a `429` once that
    counter is used up, is waited out once per request (and not at all
    while `_RATE_LIMIT_BLOCK` is set) and never advances that counter.
    """

    def __init__(self, settings: Settings) -> None:
        self._settings = settings
        self._attempt = 0
        self._rate_limit_waited = False

    def retry_after_transport_error(self) -> bool:
        """After an `httpx.TransportError`: sleep the backoff and return
        `True` to retry, or `False` (no sleep) when the attempts are used up,
        and the caller re-raises the error."""
        if self._attempt + 1 >= self._settings.edgar.retry_max_attempts:
            return False
        time.sleep(_backoff_seconds(self._attempt, self._settings, None))
        if observer := _retry_observer.get():
            observer()
        self._attempt += 1
        return True

    def retry_after_response(self, response: httpx.Response) -> bool:
        """After a response: sleep and return `True` to retry a `429`/`503`
        (until the attempts are used up) or a block (`_wait_out_block`);
        return `False` for a success, which also clears
        `_RATE_LIMIT_BLOCK`; otherwise raise `httpx.HTTPStatusError`
        (`response.raise_for_status()`: a block not waited out again, a
        last `503`, or any status this policy doesn't retry). Reads only the
        status and headers, never the body, so a streamed response is not
        consumed."""
        status = response.status_code
        if status == _RATE_LIMIT_STATUS_CODE:
            return self._wait_out_block(response)
        if status in _TRANSIENT_STATUS_CODES:
            if self._attempt + 1 < self._settings.edgar.retry_max_attempts:
                time.sleep(_backoff_seconds(self._attempt, self._settings, response))
                if observer := _retry_observer.get():
                    observer()
                self._attempt += 1
                return True
            if status == _BLOCK_429_STATUS_CODE:
                return self._wait_out_block(response)
        response.raise_for_status()
        _RATE_LIMIT_BLOCK.clear()
        return False

    def _wait_out_block(self, response: httpx.Response) -> bool:
        """SEC's rate-limit block: sleep `edgar.rate_limit_wait_seconds` and
        return `True` to retry, once per request; raise instead if this
        request already waited, or if an earlier request's wait has not
        been followed by any success (`_RATE_LIMIT_BLOCK`)."""
        if self._rate_limit_waited or _RATE_LIMIT_BLOCK.is_set():
            response.raise_for_status()
        self._rate_limit_waited = True
        _RATE_LIMIT_BLOCK.start_cooldown()
        try:
            time.sleep(self._settings.edgar.rate_limit_wait_seconds)
        finally:
            _RATE_LIMIT_BLOCK.end_cooldown()
        if observer := _retry_observer.get():
            observer()
        return True


def _execute_with_retry(
    make_request: Callable[[], httpx.Response],
    *,
    settings: Settings,
    min_interval_seconds: float,
    method: str,
    url: str,
) -> httpx.Response:
    """Call `make_request()` (`method url`; behind `_LIMITER`, which also
    spaces out every retry, and the block check, `_wait_to_send`) until it
    succeeds or `_RetryPolicy` gives up. Raises
    `httpx.TransportError` (a transport error on the last allowed attempt)
    or `httpx.HTTPStatusError` (a second `403`, a last `429`/`503`, or any
    status the policy doesn't retry) on final failure.
    """
    policy = _RetryPolicy(settings)
    while True:
        _wait_to_send(min_interval_seconds, method, url, shared_lock_path(settings))
        try:
            response = make_request()
        except httpx.TransportError:
            if policy.retry_after_transport_error():
                continue
            raise
        if policy.retry_after_response(response):
            continue
        return response


def _get(
    url: str,
    *,
    settings: Settings,
    extra_headers: dict[str, str] | None = None,
    client: httpx.Client | None = None,
) -> httpx.Response:
    """`GET url` behind the throttle, with the declared `User-Agent` and the
    module's retry policy (see module docstring)."""
    headers = {"User-Agent": _user_agent(settings), **(extra_headers or {})}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    timeout = settings.edgar.request_timeout_seconds
    min_interval_seconds = 1.0 / settings.edgar.requests_per_second

    return _execute_with_retry(
        lambda: http_client.get(url, headers=headers, timeout=timeout),
        settings=settings,
        min_interval_seconds=min_interval_seconds,
        method="GET",
        url=url,
    )


def _padded_cik(cik: str) -> str:
    return cik.strip().zfill(10)


def validate_accession(accession: str) -> None:
    """Public form of `_validate_accession`, for callers that build cache
    paths from an accession (T11d's cover and header caches)."""
    _validate_accession(accession)


def _validate_accession(accession: str) -> None:
    """`accession` must be a real EDGAR accession number, e.g. `0000320193-24-000123`.

    Guards against it flowing into a URL/filesystem path unvalidated (T2
    review round 2, safety-reviewer MUST FIX). `.fullmatch()` (round 3):
    the pattern itself carries no `^`/`$` anchors, since `fullmatch`
    already requires the whole string to match -- `$` alone can admit a
    trailing newline, which `fullmatch` cannot.
    """
    if not _ACCESSION_PATTERN.fullmatch(accession):
        raise InvalidFilingReferenceError(
            f"accession must look like 0000320193-24-000123, got {accession!r}"
        )


def _validate_relative_filename(filename: str) -> None:
    """`filename` must be a safe relative path.

    EDGAR's `primaryDocument` can be nested (e.g. `xslF25X02/primary_doc.xml`
    for an XBRL-only form like 25-NSE), so a bare "no slashes" rule is too
    strict; what must never happen is escaping the destination directory,
    resolving to nothing, or containing a character SEC's own URLs and
    common filesystems treat specially. Rejects (round 3, safety-reviewer
    MUST FIX): an empty filename; one with no real segment (e.g. `"/"` or
    `""`, split on `/`); one whose final segment is exactly `.` (worth
    rejecting explicitly -- `pathlib` would otherwise silently normalize
    `"a/."` to `"a"`, masking a malformed input rather than refusing it);
    a `..` segment; an absolute path; or any of `? # \\` anywhere in it.
    """
    if not filename:
        raise InvalidFilingReferenceError("filing filename must not be empty")
    if any(char in filename for char in _FORBIDDEN_FILENAME_CHARS):
        raise InvalidFilingReferenceError(f"unsafe filing filename: {filename!r}")
    if filename.startswith("/"):
        raise InvalidFilingReferenceError(f"unsafe filing filename: {filename!r}")

    segments = filename.split("/")
    if not any(segments):
        raise InvalidFilingReferenceError(f"unsafe filing filename: {filename!r}")
    if segments[-1] == "." or ".." in segments:
        raise InvalidFilingReferenceError(f"unsafe filing filename: {filename!r}")


def company_tickers(*, settings: Settings | None = None, client: httpx.Client | None = None) -> Any:
    """Raw company/ticker/exchange snapshot (current-only; `provenance=snapshot`)."""
    settings = settings or get_settings()
    response = _get(
        "https://www.sec.gov/files/company_tickers_exchange.json",
        settings=settings,
        client=client,
    )
    return response.json()


def submissions(
    cik: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> Any:
    """Raw filing-submissions history for `cik` (accepts any digit string; zero-padded)."""
    settings = settings or get_settings()
    response = _get(
        f"https://data.sec.gov/submissions/CIK{_padded_cik(cik)}.json",
        settings=settings,
        client=client,
    )
    return response.json()


_SUBMISSIONS_PAGE_PATTERN = re.compile(r"CIK\d{10}-submissions-\d{3}\.json")


def submissions_page(
    name: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> Any:
    """One older submissions page, named in `submissions()["filings"]["files"][i]["name"]`.

    The main payload holds only the most recent ~1,000 filings; older ones, with their
    `acceptanceDateTime`, live in these pages (T3, #84). `name` is validated so it cannot
    carry a path into the URL.
    """
    if not _SUBMISSIONS_PAGE_PATTERN.fullmatch(name):
        raise InvalidFilingReferenceError(
            f"submissions page must look like CIK0000320193-submissions-001.json, got {name!r}"
        )
    settings = settings or get_settings()
    response = _get(f"https://data.sec.gov/submissions/{name}", settings=settings, client=client)
    return response.json()


def company_facts(
    cik: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> Any:
    """Raw XBRL company-facts payload for `cik`."""
    settings = settings or get_settings()
    response = _get(
        f"https://data.sec.gov/api/xbrl/companyfacts/CIK{_padded_cik(cik)}.json",
        settings=settings,
        client=client,
    )
    return response.json()


def company_tickers_status(
    *, settings: Settings | None = None, client: httpx.Client | None = None
) -> tuple[int, Any]:
    """`company_tickers` with its HTTP status: `(status, payload)`, payload `None` unless 200."""
    response = _get(
        "https://www.sec.gov/files/company_tickers_exchange.json",
        settings=settings or get_settings(),
        client=client,
    )
    return response.status_code, (response.json() if response.status_code == 200 else None)


def submissions_status(
    cik: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> tuple[int, Any]:
    """`submissions` with its HTTP status: `(status, payload)`, payload `None` unless 200."""
    response = _get(
        f"https://data.sec.gov/submissions/CIK{_padded_cik(cik)}.json",
        settings=settings or get_settings(),
        client=client,
    )
    return response.status_code, (response.json() if response.status_code == 200 else None)


_FULL_TEXT_SEARCH_URL = "https://efts.sec.gov/LATEST/search-index"


def full_text_search(
    query: str,
    *,
    cik: str | None = None,
    start: str | None = None,
    end: str | None = None,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> tuple[int, Any]:
    """EDGAR full-text search (`efts.sec.gov`), one page: `(status, payload)`.

    Read-only research input. The URL is fixed here; `query`, `cik` (digits) and the
    ISO dates `start`/`end` go only as query parameters. Unlike the other fetches, the
    status is returned (a non-200 payload is not JSON): the caller logs it. Behind the
    same throttle, `User-Agent` and retry policy as every request in this module.
    """
    if cik is not None and not re.fullmatch(r"\d{1,10}", cik):
        raise InvalidFilingReferenceError(f"CIK must be digits, got {cik!r}")
    params = {"q": query}
    if cik is not None:
        params["ciks"] = _padded_cik(cik)
    if start is not None or end is not None:
        params["dateRange"] = "custom"
        if start is not None:
            params["startdt"] = start
        if end is not None:
            params["enddt"] = end
    settings = settings or get_settings()
    url = str(httpx.URL(_FULL_TEXT_SEARCH_URL, params=params))
    response = _get(url, settings=settings, client=client)
    return response.status_code, (response.json() if response.status_code == 200 else None)


_DAILY_INDEX_ROOT = "https://www.sec.gov/Archives/edgar/daily-index"


def _index_period(year: int, quarter: int) -> str:
    from tradepartner.adapters.edgar_source import CENSUS_FIRST_YEAR

    if year < CENSUS_FIRST_YEAR or quarter not in (1, 2, 3, 4):
        raise ValueError(f"invalid EDGAR index quarter: {year} QTR{quarter}")
    return f"{year}/QTR{quarter}"


def daily_index_file_path(
    year: int, quarter: int, name: str, *, settings: Settings | None = None
) -> Path:
    """Validated local path for one cached daily form index."""
    period = _index_period(year, quarter)
    match = DAILY_FORM_NAME.fullmatch(name)
    if match is None or int(match[1]) != year or (int(match[2]) - 1) // 3 + 1 != quarter:
        raise InvalidFilingReferenceError(f"not a daily form file for {period}: {name!r}")
    settings = settings or get_settings()
    return Path(settings.edgar.cache_dir) / "daily-index" / period / name


def daily_index_listing(
    year: int,
    quarter: int,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> Any:
    """SEC's JSON quarter directory listing, fetched through the shared limiter."""
    period = _index_period(year, quarter)
    settings = settings or get_settings()
    return _get(f"{_DAILY_INDEX_ROOT}/{period}/index.json", settings=settings, client=client).json()


def daily_index_file(
    year: int,
    quarter: int,
    file: DailyIndexFile,
    *,
    refresh: bool = False,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> Path:
    """Cache a listed daily file; preserve old raw bytes when SEC re-posts it.

    The caller must pass a file from `parse_daily_listing`, so no guessed date
    reaches the request. Its opaque listing fields determine cache freshness.
    """
    settings = settings or get_settings()
    dest = daily_index_file_path(year, quarter, file.name, settings=settings)
    period = _index_period(year, quarter)
    if file.path != f"daily-index/{period}/{file.name}":
        raise InvalidFilingReferenceError(f"daily index path does not match {file.name!r}")
    sidecar = dest.with_name(f"{dest.name}.listing.json")
    cursor = {"last_modified": file.last_modified, "size": file.size}
    if dest.is_file() and sidecar.is_file() and not refresh:
        try:
            if sidecar.stat().st_size > _VALIDATORS_SIDECAR_MAX_BYTES:
                raise ValueError("daily index sidecar too large")
            saved = json.loads(sidecar.read_text())
            stat = dest.stat()
            if (
                isinstance(saved, dict)
                and all(saved.get(key) == value for key, value in cursor.items())
                and saved.get("body_size") == stat.st_size
                and saved.get("body_mtime_ns") == stat.st_mtime_ns
            ):
                return dest
        except (OSError, ValueError):
            pass
    response = _get(f"{_DAILY_INDEX_ROOT}/{period}/{file.name}", settings=settings, client=client)
    body = response.content
    if dest.is_file():
        old = dest.read_bytes()
        if old != body:
            snapshot = dest.with_name(f"{dest.name}.{hashlib.sha256(old).hexdigest()}.snapshot")
            if not snapshot.is_file():
                write_atomic(snapshot, old)
    if not dest.is_file() or old != body:
        write_atomic(dest, body)
    stat = dest.stat()
    fetch = {  # plan T347: the URL and UTC fetch time of these exact bytes
        "url": str(response.url),
        "fetched_at": datetime.now(UTC).isoformat(),
        "sha256": hashlib.sha256(body).hexdigest(),
    }
    write_atomic(
        sidecar,
        json.dumps(
            {**cursor, **fetch, "body_size": stat.st_size, "body_mtime_ns": stat.st_mtime_ns}
        ).encode(),
    )
    return dest


def daily_index_fetch(path: Path, sha256: str) -> tuple[str | None, datetime | None]:
    """The URL and UTC fetch time `daily_index_file` recorded for the cached daily
    file at `path` whose SHA-256 is `sha256` (plan T347), or `(None, None)` for a
    file cached before that, an unreadable record, or a record of other bytes."""
    try:
        record = json.loads(path.with_name(f"{path.name}.listing.json").read_text())
        url, at = record["url"], datetime.fromisoformat(record["fetched_at"])
        recorded = record["sha256"]
    except (OSError, ValueError, KeyError, TypeError):
        return None, None
    if not isinstance(url, str) or at.utcoffset() is None or recorded != sha256:
        return None, None
    return url, at.astimezone(UTC)


def cached_daily_index_files(
    year: int,
    quarter: int,
    names: Iterable[str],
    *,
    settings: Settings | None = None,
) -> tuple[Path, ...]:
    """Read cached daily files for a rebuild; fail closed when one is missing."""
    settings = settings or get_settings()
    paths = tuple(daily_index_file_path(year, quarter, name, settings=settings) for name in names)
    for path in paths:
        if not path.is_file():
            raise FileNotFoundError(path)
    return paths


def cached_quarterly_index(
    year: int,
    quarter: int,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> tuple[Path, bool]:
    """Conditionally fetch a settled quarter; retain changed old bodies by hash.

    Call for settled quarters only. Return the rebuild cache path and whether
    decoded bytes changed. A 304 leaves it untouched; a differing 200 replaces it.
    """
    period = _index_period(year, quarter)
    settings = settings or get_settings()
    dest = Path(settings.edgar.cache_dir) / "index" / f"{year}-QTR{quarter}.idx.gz"
    headers = _conditional_headers(dest, archive_kind="gzip")
    url = f"https://www.sec.gov/Archives/edgar/full-index/{period}/form.idx"
    try:
        response = _get(url, settings=settings, extra_headers=headers, client=client)
    except httpx.HTTPStatusError as error:
        if error.response.status_code != httpx.codes.NOT_MODIFIED:
            raise
        response = error.response
        _RATE_LIMIT_BLOCK.clear()
    if response.status_code == httpx.codes.NOT_MODIFIED:
        if not headers or not dest.is_file():
            raise ValueError("quarterly index returned 304 without a cached validated copy")
        return dest, False
    body = response.content
    if dest.is_file():
        old_encoded = dest.read_bytes()
        try:
            old = gzip.decompress(old_encoded)
        except (OSError, EOFError, zlib.error):
            old = None
        if old == body:
            _write_validators(dest, response.headers)
            return dest, False
        digest = hashlib.sha256(old if old is not None else old_encoded).hexdigest()
        snapshot = dest.with_name(f"{dest.name}.{digest}.snapshot")
        if not snapshot.is_file():
            write_atomic(snapshot, gzip.compress(old, mtime=0) if old is not None else old_encoded)
    write_atomic(dest, gzip.compress(body, mtime=0))
    _write_validators(dest, response.headers)
    return dest, True


def filing_index_quarter(
    year: int,
    qtr: int,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> str:
    """Raw full-index `form.idx` text for one calendar quarter."""
    if qtr not in (1, 2, 3, 4):
        raise ValueError(f"qtr must be 1-4, got {qtr}")
    settings = settings or get_settings()
    response = _get(
        f"https://www.sec.gov/Archives/edgar/full-index/{year}/QTR{qtr}/form.idx",
        settings=settings,
        client=client,
    )
    return response.text


def filing_sgml_header(
    cik: str,
    accession: str,
    *,
    header_bytes: int | None = None,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> str:
    """The first `header_bytes` (default `edgar.header_bytes`) of a filing's full
    submission `.txt` (the SGML header).

    `accession` is the dashed form (`0000320193-24-000123`); the header
    lives at the top of `.../{accession-nodash}/{accession}.txt`.
    """
    _validate_accession(accession)
    settings = settings or get_settings()
    effective_header_bytes = (
        header_bytes if header_bytes is not None else settings.edgar.header_bytes
    )
    accession_nodash = accession.replace("-", "")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_nodash}/{accession}.txt"
    response = _get(
        url,
        settings=settings,
        extra_headers={"Range": f"bytes=0-{effective_header_bytes - 1}"},
        client=client,
    )
    return response.text


def _filing_url(cik: str, accession: str, filename: str) -> str:
    """The Archives URL of one file in a filing's folder; `accession` is the
    dashed form and `filename` already validated."""
    return (
        f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/"
        f"{accession.replace('-', '')}/{filename}"
    )


def _filing_xml_url(cik: str, accession: str, filename: str) -> str:
    if not re.fullmatch(r"\d{1,10}", cik):
        raise InvalidFilingReferenceError(f"filing CIK must be digits, got {cik!r}")
    _validate_accession(accession)
    _validate_relative_filename(filename)
    if not filename.lower().endswith(".xml"):
        raise InvalidFilingReferenceError(f"filing document is not XML: {filename!r}")
    return _filing_url(cik, accession, filename)


def filing_xml(
    cik: str,
    accession: str,
    filename: str,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> str:
    """Fetch one accession's XML through the shared EDGAR limiter and retry policy."""
    url = _filing_xml_url(cik, accession, filename)
    settings = settings or get_settings()
    return _get(url, settings=settings, client=client).text


@dataclass(frozen=True)
class FetchedXml:
    """One fetched filing XML (plan T348): its URL, the response's exact bytes (the
    body kept before parse), the decoded text the parser reads, as `filing_xml`
    returns it, and the UTC time the response arrived."""

    url: str
    body: bytes
    text: str
    fetched_at: datetime


def fetch_filing_xml(
    cik: str,
    accession: str,
    filename: str,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> FetchedXml:
    """`filing_xml`'s one request, keeping the raw bytes, URL and fetch time."""
    url = _filing_xml_url(cik, accession, filename)
    settings = settings or get_settings()
    response = _get(url, settings=settings, client=client)
    return FetchedXml(url, response.content, response.text, datetime.now(UTC))


def filing_index(
    cik: str,
    accession: str,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> list[str]:
    """The file names a filing's `index.json` lists (#1597, T184b).

    Only the names are returned, in the listing's order: the one thing the
    filename readings take from the index. A payload that is not JSON, not
    an object with a `directory.item` list, or holds an item with no string
    `name` raises `ValueError` (a malformed index is a failure the caller
    counts and retries, never an empty listing read as "no instance")."""
    _validate_accession(accession)
    settings = settings or get_settings()
    response = _get(_filing_url(cik, accession, "index.json"), settings=settings, client=client)
    try:
        items = response.json()["directory"]["item"]
        if not isinstance(items, list):
            raise TypeError("directory.item is not a list")
        names = [item["name"] for item in items]
        if not all(isinstance(name, str) for name in names):
            raise TypeError("an index item has no string name")
    except (KeyError, TypeError, AttributeError) as error:  # JSONDecodeError is a ValueError
        raise ValueError(f"malformed filing index.json for {accession}: {error!r}") from error
    return names


#: How much a streamed document must grow between two `stop_when` checks.
_STOP_CHECK_BYTES = 64 * 1024


def filing_document_head(
    cik: str,
    accession: str,
    filename: str,
    *,
    max_bytes: int,
    stop_when: Callable[[bytes], bool] | None = None,
    on_status: Callable[[int], None] | None = None,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
) -> bytes:
    """The first `max_bytes` of one filing document, streamed (#1597, T184b).

    `on_status`, when given, is called with the final response's HTTP status, and a
    non-2xx response then returns `b""` without reading its body (an error page is never
    returned as the document); without it the behaviour is unchanged.

    The download itself stops: chunks are read only until the buffer holds
    `max_bytes` or `stop_when(buffer)` is true (checked after each chunk),
    and the connection is closed with the rest unread, so a 40 MB document
    costs at most the cap plus one chunk. The bytes are returned in memory
    and never written to disk. Behind the throttle, the `User-Agent` and
    the module's retry policy, as every request here."""
    if max_bytes <= 0:
        raise ValueError(f"max_bytes must be positive, got {max_bytes}")
    _validate_accession(accession)
    _validate_relative_filename(filename)
    settings = settings or get_settings()
    url = _filing_url(cik, accession, filename)
    headers = {"User-Agent": _user_agent(settings)}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    timeout = settings.edgar.request_timeout_seconds
    min_interval_seconds = 1.0 / settings.edgar.requests_per_second
    policy = _RetryPolicy(settings)
    while True:
        _wait_to_send(min_interval_seconds, "GET", url, shared_lock_path(settings))
        buffer = bytearray()
        try:
            with http_client.stream("GET", url, headers=headers, timeout=timeout) as response:
                if policy.retry_after_response(response):
                    continue
                if on_status is not None:
                    on_status(response.status_code)
                    if not response.is_success:
                        return b""
                checked = 0
                for chunk in response.iter_bytes():
                    buffer += chunk
                    if len(buffer) >= max_bytes:
                        break
                    # The predicate rescans the buffer: ask it once per
                    # `_STOP_CHECK_BYTES` of growth, not once per chunk.
                    if stop_when is not None and len(buffer) - checked >= _STOP_CHECK_BYTES:
                        checked = len(buffer)
                        if stop_when(bytes(buffer)):
                            break
        except httpx.TransportError:
            if policy.retry_after_transport_error():
                continue
            raise
        return bytes(buffer[:max_bytes])


def write_atomic(path: Path, data: bytes) -> None:
    """Write `data` to `path` through a temp file in the same directory and
    `os.replace`, so a reader never sees a half-written cache file."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as file:
            file.write(data)
        os.replace(tmp, path)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise


def cached_filing_path(
    cik: str, accession: str, filename: str, *, settings: Settings | None = None
) -> Path:
    """Where `download_filing_file` keeps one filing file under `edgar.cache_dir`.

    Pure: validates `accession` and `filename` and checks the resolved path
    stays inside the cache directory; touches neither disk nor network.
    """
    _validate_accession(accession)
    _validate_relative_filename(filename)
    settings = settings or get_settings()
    cache_dir = Path(settings.edgar.cache_dir).resolve()
    dest = (cache_dir / str(int(cik)) / accession.replace("-", "") / filename).resolve()
    if not dest.is_relative_to(cache_dir):
        raise InvalidFilingReferenceError(f"resolved path escapes edgar.cache_dir: {dest}")
    return dest


def download_filing_file(
    cik: str,
    accession: str,
    filename: str,
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    max_bytes: int | None = None,
) -> Path:
    """Download one file from a filing's index into `edgar.cache_dir`; return its path.

    Used by `edgartools` (T11) to parse a downloaded cover page's iXBRL;
    this function only fetches and caches the bytes, never parses them.
    `accession` and `filename` are validated first (`cached_filing_path`),
    before anything else, so a file already sitting at an unsafe target is
    never returned. A file already present is returned without a request (a
    filing never changes); a new one is written atomically. When `max_bytes`
    is set, both cached and streamed documents must fit the limit.
    """
    settings = settings or get_settings()
    dest = cached_filing_path(cik, accession, filename, settings=settings)
    if dest.is_file():
        if max_bytes is not None and dest.stat().st_size > max_bytes:
            raise FilingTooLargeError(f"filing document exceeds {max_bytes} bytes")
        return dest
    accession_nodash = accession.replace("-", "")
    url = f"https://www.sec.gov/Archives/edgar/data/{int(cik)}/{accession_nodash}/{filename}"
    if max_bytes is None:
        response = _get(url, settings=settings, client=client)
        body = response.content
    else:
        body = _bounded_get(url, max_bytes=max_bytes, settings=settings, client=client)
    write_atomic(dest, body)
    return dest


class FilingTooLargeError(ValueError):
    """A filing document exceeded its configured byte limit."""


def _bounded_get(
    url: str, *, max_bytes: int, settings: Settings, client: httpx.Client | None
) -> bytes:
    """Stream one filing through the normal EDGAR retry policy and byte cap."""
    headers = {"User-Agent": _user_agent(settings)}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    policy = _RetryPolicy(settings)
    while True:
        _wait_to_send(
            1.0 / settings.edgar.requests_per_second, "GET", url, shared_lock_path(settings)
        )
        try:
            with http_client.stream(
                "GET", url, headers=headers, timeout=settings.edgar.request_timeout_seconds
            ) as response:
                if policy.retry_after_response(response):
                    continue
                content_length = response.headers.get("Content-Length")
                if (
                    content_length is not None
                    and content_length.isdecimal()
                    and int(content_length) > max_bytes
                ):
                    raise FilingTooLargeError(f"filing document exceeds {max_bytes} bytes")
                body = bytearray()
                for chunk in response.iter_bytes():
                    if len(body) + len(chunk) > max_bytes:
                        raise FilingTooLargeError(f"filing document exceeds {max_bytes} bytes")
                    body.extend(chunk)
                return bytes(body)
        except httpx.TransportError:
            if policy.retry_after_transport_error():
                continue
            raise


def _stream_to(url: str, dest: Path, *, settings: Settings, client: httpx.Client | None) -> Path:
    """Stream `url` to `dest` behind the throttle and `User-Agent`, the
    module's retry policy, and one re-download if it arrives corrupt, through
    a temp file and `os.replace`; a conditional `GET` against the cached copy,
    kept as it is on a `304` (#2594)."""
    return _stream_to_with_headers(url, dest, settings=settings, client=client, conditional=True)[0]


def _write_stream_to_temp(dest: Path, chunks: Iterable[bytes]) -> Path:
    """Write `chunks` to a new temp file beside `dest` and return its path,
    leaving `dest` untouched; the caller checks it and then `os.replace`s it
    over `dest` or deletes it (`_replace_if_valid_zip`). A mid-stream
    failure deletes the temp file before re-raising."""
    fd, tmp = tempfile.mkstemp(dir=dest.parent, prefix=f".{dest.name}.", suffix=".tmp")
    try:
        with os.fdopen(fd, "wb") as file:
            for chunk in chunks:
                file.write(chunk)
    except BaseException:
        Path(tmp).unlink(missing_ok=True)
        raise
    return Path(tmp)


def _replace_if_valid_zip(tmp: Path, dest: Path, *, stale: Path | None = None) -> bool:
    """Move `tmp` over `dest` if it is a sound zip and return `True`; else
    delete it and return `False`, leaving any previous `dest` in place
    (#761: the check runs before `os.replace`, never after). `tmp` is gone
    either way, including on an error. `stale` (the old copy's validators
    sidecar, #2594) is deleted just before the replace, so it never describes
    a zip it was not written for."""
    try:
        if _zip_is_corrupt(tmp):
            return False
        if stale is not None:
            stale.unlink(missing_ok=True)
        os.replace(tmp, dest)
        return True
    finally:
        tmp.unlink(missing_ok=True)


def _zip_is_corrupt(path: Path) -> bool:
    """Whether `path` is a truncated or corrupted download (research #572
    P10): it fails to open as a zip (`BadZipFile`), a member's deflate data
    won't inflate (`zlib.error`) or ends early (`EOFError`), or its own CRC
    check (`testzip()`) names a bad member. `testzip()` itself catches only
    `BadZipFile`, so the other two would otherwise escape as raw errors
    instead of triggering the re-download (#554 quant-auditor pass 1)."""
    try:
        with zipfile.ZipFile(path) as archive:
            return archive.testzip() is not None
    except (zipfile.BadZipFile, zlib.error, EOFError):
        return True


#: The response validators a conditional bulk `GET` keeps (#2594), as
#: `(sidecar key, response header, request header)`.
_VALIDATORS = (
    ("last_modified", "Last-Modified", "If-Modified-Since"),
    ("etag", "ETag", "If-None-Match"),
)


#: A validators sidecar holds a size and two short header values; anything
#: larger is not one this module wrote, and is refused before it is parsed.
_VALIDATORS_SIDECAR_MAX_BYTES = 4096


def _usable_validator(value: object) -> bool:
    """Whether `value` may go into a request header: a non-blank, printable
    ASCII string (so never a CR/LF or other control character)."""
    return (
        isinstance(value, str) and bool(value.strip()) and value.isascii() and value.isprintable()
    )


def _validators_path(dest: Path) -> Path:
    """The sidecar beside a cached bulk zip holding its response validators
    and size (#2594); kept next to the file, never in the store."""
    return dest.with_name(f"{dest.name}.validators.json")


def bulk_built_at(dest: Path) -> datetime | None:
    """When the cached bulk archive at `dest` was built, as tz-aware UTC: its
    sidecar's `Last-Modified` (#2594) while the sidecar's size and mtime bind
    it to the file, else the file's mtime (written after SEC built it); `None`
    with no file."""
    try:
        stat = dest.stat()
    except OSError:
        return None
    try:
        sidecar = json.loads(_validators_path(dest).read_text())
        if (
            isinstance(sidecar, dict)
            and sidecar.get("size") == stat.st_size
            and sidecar.get("mtime_ns") == stat.st_mtime_ns
            and isinstance(sidecar.get("last_modified"), str)
        ):
            built = parsedate_to_datetime(sidecar["last_modified"])
            if built.tzinfo is not None:
                return built.astimezone(UTC)
    except (OSError, ValueError, TypeError, RecursionError):
        pass
    return datetime.fromtimestamp(stat.st_mtime, UTC)


def _conditional_headers(dest: Path, *, archive_kind: str = "zip") -> dict[str, str]:
    """`If-Modified-Since` / `If-None-Match` for the archive cached at `dest`, from
    its sidecar. Empty headers request an unconditional GET when the cached
    archive, its sidecar, or its validators are absent or invalid. The size
    cap and size/mtime binding prevent a stale sidecar from validating a
    replaced file. `archive_kind` selects zip or gzip integrity checking."""
    sidecar_path = _validators_path(dest)
    try:
        if sidecar_path.stat().st_size > _VALIDATORS_SIDECAR_MAX_BYTES:
            return {}
        sidecar = json.loads(sidecar_path.read_text())
        stat = dest.stat()
        if archive_kind == "zip":
            with zipfile.ZipFile(dest):
                pass
        elif archive_kind == "gzip":
            gzip.decompress(dest.read_bytes())
        else:
            raise ValueError(f"unknown archive kind: {archive_kind}")
    except (OSError, ValueError, RecursionError, zipfile.BadZipFile, EOFError, zlib.error):
        return {}
    if (
        not isinstance(sidecar, dict)
        or sidecar.get("size") != stat.st_size
        or sidecar.get("mtime_ns") != stat.st_mtime_ns
    ):
        return {}
    present = {
        request_header: sidecar[key]
        for key, _response_header, request_header in _VALIDATORS
        if sidecar.get(key) is not None
    }
    if not all(_usable_validator(value) for value in present.values()):
        return {}
    return present


def _write_validators(dest: Path, headers: httpx.Headers) -> None:
    """Record the validators of the zip just written to `dest` in its sidecar
    (atomically), or leave none when the response sent no validator or any
    validator that is not printable ASCII (`_usable_validator`)."""
    validators = {
        key: value
        for key, response_header, _request_header in _VALIDATORS
        if (value := headers.get(response_header, "").strip())
    }
    if validators and all(_usable_validator(value) for value in validators.values()):
        stat = dest.stat()
        payload = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, **validators}
        write_atomic(_validators_path(dest), json.dumps(payload).encode())


def _stream_to_with_headers(
    url: str,
    dest: Path,
    *,
    settings: Settings,
    client: httpx.Client | None,
    conditional: bool = False,
) -> tuple[Path, httpx.Headers]:
    """As `_stream_to`, but also returns the response headers (T11c: `Last-
    Modified`, `ETag` and `Content-Length` go into the FSN period manifest).

    Every destination streamed through this function is a zip
    (`bulk_submissions`, `bulk_company_facts`, `fsn_zip`): once a response
    streams cleanly to a temp file beside `dest`, the temp file is opened
    and CRC-checked (`_zip_is_corrupt`) and only a sound one replaces
    `dest`; a corrupt or truncated result is re-downloaded once more, and a
    second corrupt result raises `zipfile.BadZipFile` with the previous
    `dest` (if any) untouched (#761). The
    status and transport-error decisions are `_RetryPolicy`'s, the same as
    every other request here.

    With `conditional` (#2594) the request carries the cached copy's
    validators (`_conditional_headers`); a `304` returns `dest` as it stands,
    with no write, and a `200` that replaces `dest` records its validators
    for the next run. A `304` to a request that sent no validator raises, as
    any other unexpected status.
    """
    headers = {"User-Agent": _user_agent(settings)}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    timeout = settings.edgar.request_timeout_seconds
    min_interval_seconds = 1.0 / settings.edgar.requests_per_second
    dest.parent.mkdir(parents=True, exist_ok=True)
    validator_headers = _conditional_headers(dest) if conditional else {}
    headers.update(validator_headers)
    sent_validator = bool(validator_headers)

    policy = _RetryPolicy(settings)
    zip_redownloaded = False
    while True:
        _wait_to_send(min_interval_seconds, "GET", url, shared_lock_path(settings))
        try:
            with http_client.stream("GET", url, headers=headers, timeout=timeout) as response:
                if sent_validator and response.status_code == httpx.codes.NOT_MODIFIED:
                    _RATE_LIMIT_BLOCK.clear()
                    return dest, response.headers
                if policy.retry_after_response(response):
                    continue
                response_headers = response.headers
                tmp = _write_stream_to_temp(dest, response.iter_bytes())
        except httpx.TransportError:
            if policy.retry_after_transport_error():
                continue
            raise

        stale = _validators_path(dest) if conditional else None
        if not _replace_if_valid_zip(tmp, dest, stale=stale):
            if zip_redownloaded:
                raise zipfile.BadZipFile(f"{dest} still corrupt after one re-download")
            zip_redownloaded = True
            continue
        if conditional:
            # The zip is already in place; a sidecar that cannot be written only
            # costs the next run an unconditional `GET`, never this download.
            with suppress(OSError):
                _write_validators(dest, response_headers)
        return dest, response_headers


# --- SEC Financial Statement and Notes data sets (T11c) ---------------------

_FSN_PAGE_URL = (
    "https://www.sec.gov/data-research/sec-markets-data/financial-statement-notes-data-sets"
)
_FSN_ZIP_URL = (
    "https://www.sec.gov/files/dera/data/financial-statement-notes-data-sets/{period}_notes.zip"
)
# The data-set page's href to one period's zip. Never a hardcoded
# quarter-to-month boundary: SEC rolls months into quarters after the fact
# (#174 F1, F10), so both `\d{4}q[1-4]` and `\d{4}_\d{2}` period spellings
# are matched, and the caller (`fsn_periods`) sorts them, not this pattern.
_FSN_PERIOD = r"\d{4}q[1-4]|\d{4}_(?:0[1-9]|1[0-2])"
_FSN_PERIOD_RE = re.compile(_FSN_PERIOD)
_FSN_PERIOD_PATTERN = re.compile(
    rf"/files/dera/data/financial-statement-notes-data-sets/({_FSN_PERIOD})_notes\.zip"
)


def is_fsn_period(period: str) -> bool:
    """Whether `period` is spelled `YYYYqN` or `YYYY_MM` (month 01 to 12)."""
    return _FSN_PERIOD_RE.fullmatch(period) is not None


def _validate_fsn_period(period: str) -> None:
    """`period` must be `YYYYqN` or `YYYY_MM` before it reaches a URL or a
    path under `edgar.cache_dir` (as `_validate_accession` guards accessions)."""
    if not _FSN_PERIOD_RE.fullmatch(period):
        raise InvalidFilingReferenceError(f"not an FSN period: {period!r}")


def _fsn_period_sort_key(period: str) -> tuple[int, int, int]:
    """`(year, month, rank)` for a period spelled `YYYYqN` or `YYYY_MM`, so
    mixed quarterly/monthly periods sort oldest first and deterministically:
    a quarter sorts at its first month, ahead of the months it later split
    into (rank 0 before 1), never by the order the page happened to list."""
    if "q" in period:
        year, qtr = period.split("q")
        return int(year), int(qtr) * 3 - 2, 0
    year, month = period.split("_")
    return int(year), int(month), 1


def fsn_period_year(period: str) -> int:
    """The calendar year of an FSN period spelled `YYYYqN` or `YYYY_MM`."""
    return _fsn_period_sort_key(period)[0]


def fsn_page_html(*, settings: Settings | None = None, client: httpx.Client | None = None) -> str:
    """The raw FSN data-set page (the recorder writes this verbatim as
    `tests/fixtures/edgar/fsn/page.html`; `fsn_periods` parses it)."""
    settings = settings or get_settings()
    return _get(_FSN_PAGE_URL, settings=settings, client=client).text


def fsn_periods(
    *, settings: Settings | None = None, client: httpx.Client | None = None
) -> list[str]:
    """Every FSN period (`"2015q1"`, `"2026_02"`, ...) on the data-set page,
    oldest first. Raises `ValueError` if the page names none."""
    text = fsn_page_html(settings=settings, client=client)
    periods = sorted(set(_FSN_PERIOD_PATTERN.findall(text)), key=_fsn_period_sort_key)
    if not periods:
        raise ValueError("fsn_periods: no FSN periods found on the data-set page")
    return periods


def fsn_zip(
    period: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> tuple[Path, httpx.Headers]:
    """Stream one FSN period's zip into `edgar.cache_dir/fsn/`; returns its
    path and response headers (`_stream_to_with_headers`). A 404 (an
    unlisted or malformed period) propagates as `httpx.HTTPStatusError`."""
    _validate_fsn_period(period)
    settings = settings or get_settings()
    dest = Path(settings.edgar.cache_dir) / "fsn" / f"{period}_notes.zip"
    return _stream_to_with_headers(
        _FSN_ZIP_URL.format(period=period), dest, settings=settings, client=client
    )


def fsn_validators(
    period: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> httpx.Headers:
    """A plain, unconditional `HEAD` of one FSN period's zip, behind the same
    throttle, retry and `User-Agent` as every other request here; returns
    the response headers (`Last-Modified`, `ETag`, `Content-Length`) so the
    caller can compare them with the period's manifest."""
    _validate_fsn_period(period)
    settings = settings or get_settings()
    url = _FSN_ZIP_URL.format(period=period)
    headers = {"User-Agent": _user_agent(settings)}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    min_interval_seconds = 1.0 / settings.edgar.requests_per_second
    timeout = settings.edgar.request_timeout_seconds

    response = _execute_with_retry(
        lambda: http_client.request("HEAD", url, headers=headers, timeout=timeout),
        settings=settings,
        min_interval_seconds=min_interval_seconds,
        method="HEAD",
        url=url,
    )
    return response.headers


# --- SEC insider transactions data sets (T305b, #2498) -----------------------

#: Where SEC serves a quarter's zip, tried in order; the first non-404 wins. The
#: data-set page lists 2006q1 to 2026q1 under `structureddata` and 2026q2 onward under
#: `datastandardsinnovation` (#2728: 2026q2 404'd on the first path only and was
#: counted as a missing quarter). The legacy path goes first: it holds every quarter
#: but the newest, so a run pays one extra request per quarter published after the move.
_INSIDER_BULK_URLS = (
    "https://www.sec.gov/files/structureddata/data/insider-transactions-data-sets/"
    "{quarter}_form345.zip",
    "https://www.sec.gov/files/datastandardsinnovation/data/insider-transactions-data-sets/"
    "{quarter}_form345.zip",
)
_INSIDER_QUARTER_RE = re.compile(r"\d{4}q[1-4]")


def _validate_insider_quarter(quarter: str) -> None:
    """`quarter` must be `YYYYqN` before it reaches a URL or a path under
    `edgar.cache_dir` (as `_validate_fsn_period` guards FSN periods)."""
    if not _INSIDER_QUARTER_RE.fullmatch(quarter):
        raise InvalidFilingReferenceError(f"not an insider data-set quarter: {quarter!r}")


def insider_bulk_zip(
    quarter: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> tuple[Path, httpx.Headers] | None:
    """Stream one filing quarter's Insider Transactions Data Set (`YYYYqN`, the DERA
    `<quarter>_form345.zip`) into `edgar.cache_dir/insider/`; returns its path and
    response headers (`Last-Modified`, `Content-Length`), through
    `_stream_to_with_headers`: the shared limiter, the one retry policy and the zip
    CRC check. Each of `_INSIDER_BULK_URLS` is tried in turn; a 404 on every one returns
    `None`: the quarter is not published (the caller decides whether that is the current
    quarter or a missing one). Any other failure raises."""
    _validate_insider_quarter(quarter)
    settings = settings or get_settings()
    dest = Path(settings.edgar.cache_dir) / "insider" / f"{quarter}_form345.zip"
    for template in _INSIDER_BULK_URLS:
        url = template.format(quarter=quarter)
        try:
            fetched = _stream_to_with_headers(url, dest, settings=settings, client=client)
        except httpx.HTTPStatusError as error:
            if error.response.status_code != httpx.codes.NOT_FOUND:
                raise
            continue
        # Plan T348: the URL, UTC fetch time and SHA-256 of these bytes, for the
        # Form 4 writer's manifest (`form4_bulk_route.insider_zip_fetch`); the hash
        # ties the record to the bytes, so a stale record is never cited.
        digest = hashlib.sha256()
        with fetched[0].open("rb") as handle:
            for block in iter(lambda: handle.read(1 << 20), b""):
                digest.update(block)
        stamp = {
            "url": url,
            "fetched_at": datetime.now(UTC).isoformat(),
            "sha256": digest.hexdigest(),
        }
        write_atomic(insider_fetch_path(dest), json.dumps(stamp).encode())
        return fetched
    return None


def insider_fetch_path(zip_path: Path) -> Path:
    """The fetch record beside an insider zip: `<quarter>_form345.fetch.json`."""
    return zip_path.with_name(zip_path.name.removesuffix(".zip") + ".fetch.json")


def insider_bulk_validators(
    quarter: str, *, settings: Settings | None = None, client: httpx.Client | None = None
) -> httpx.Headers | None:
    """An unconditional `HEAD` of one quarter's insider zip behind the same limiter,
    retry and `User-Agent`; returns the validators (`Last-Modified`, `ETag`,
    `Content-Length`) the cached zip is compared with, or `None` when every one of
    `_INSIDER_BULK_URLS` is a 404."""
    _validate_insider_quarter(quarter)
    settings = settings or get_settings()
    headers = {"User-Agent": _user_agent(settings)}
    http_client = (
        client if client is not None else _default_client(settings.edgar.request_timeout_seconds)
    )
    timeout = settings.edgar.request_timeout_seconds

    def head(url: str) -> Callable[[], httpx.Response]:
        return lambda: http_client.request("HEAD", url, headers=headers, timeout=timeout)

    for template in _INSIDER_BULK_URLS:
        url = template.format(quarter=quarter)
        try:
            response = _execute_with_retry(
                head(url),
                settings=settings,
                min_interval_seconds=1.0 / settings.edgar.requests_per_second,
                method="HEAD",
                url=url,
            )
        except httpx.HTTPStatusError as error:
            if error.response.status_code != httpx.codes.NOT_FOUND:
                raise
            continue
        return response.headers
    return None


def bulk_submissions(
    *, settings: Settings | None = None, client: httpx.Client | None = None
) -> Path:
    """The nightly `submissions.zip` (every CIK's submissions and older pages,
    rebuilt about 03:00 ET), streamed to `edgar.cache_dir/bulk/submissions.zip`
    with a conditional `GET`: a `304` keeps the cached copy (#2594)."""
    settings = settings or get_settings()
    return _stream_to(
        "https://www.sec.gov/Archives/edgar/daily-index/bulkdata/submissions.zip",
        Path(settings.edgar.cache_dir) / "bulk" / "submissions.zip",
        settings=settings,
        client=client,
    )


def bulk_company_facts(
    *,
    settings: Settings | None = None,
    client: httpx.Client | None = None,
    reuse_cached: bool = False,
) -> Path:
    """The nightly `companyfacts.zip`, streamed to `edgar.cache_dir/bulk/companyfacts.zip`
    with a conditional `GET`: a `304` keeps the cached copy (#2594).

    With `reuse_cached` (`ingest --bulk-from-cache`, #660) the file already
    there is returned as it stands with no request, provided it opens as a
    zip; a missing file or one that does not open raises `BadZipFile`
    rather than falling back to a download."""
    settings = settings or get_settings()
    dest = Path(settings.edgar.cache_dir) / "bulk" / "companyfacts.zip"
    if reuse_cached:
        try:
            with zipfile.ZipFile(dest):
                pass
        except (OSError, zipfile.BadZipFile) as error:
            raise zipfile.BadZipFile(
                f"{dest}: reuse_cached needs a companyfacts.zip that opens as a zip: {error}"
            ) from error
        return dest
    return _stream_to(
        "https://www.sec.gov/Archives/edgar/daily-index/xbrl/companyfacts.zip",
        dest,
        settings=settings,
        client=client,
    )
