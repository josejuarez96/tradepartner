"""Offline tests for `adapters.edgar_raw`: no real network access.

Every HTTP call is served by an `httpx.MockTransport`-backed client
injected via the `client=` parameter every public function accepts, so
these run in CI (unlike `test_edgar_raw.py`'s real-API smoke tests, which
need `RUN_NETWORK_TESTS=1`). Covers the throttle, the retry/backoff
behavior, the declared `User-Agent`, credential errors, and the
path-safety checks on `download_filing_file` (T2 review round 2,
safety-reviewer MUST FIX).
"""

from __future__ import annotations

import io
import json
import os
import random
import threading
import zipfile
import zlib
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from tradepartner.adapters import edgar_raw
from tradepartner.config import Settings

_Handler = Callable[[httpx.Request], httpx.Response]


def _valid_zip_bytes(member: str = "a.txt", content: bytes = b"hi") -> bytes:
    """A real, openable zip (unlike a bare `b"PK ..."` placeholder), so tests
    that aren't about zip-corruption detection don't trip it by accident.

    A fixed `date_time` makes two calls byte-identical regardless of when each
    runs: `ZipInfo` otherwise stamps "now" (2-second resolution) at construction,
    so a caller that builds one copy to write to a cache and a second to compare
    against it (as `test_reuse_cached_returns_the_cached_companyfacts_zip_with_no_
    request` below does) would intermittently see different bytes for identical
    content whenever those two calls straddled a clock tick — observed failing
    under a full, loaded `-n auto` run and passing every time in isolation (#1126).
    """
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr(zipfile.ZipInfo(member, date_time=(2020, 1, 1, 0, 0, 0)), content)
    return buffer.getvalue()


@pytest.fixture(autouse=True)
def _reset_rate_limiter() -> None:
    """The module-level `_LIMITER` is a process-wide singleton; start each
    test with no memory of a previous call, so timing assertions are
    deterministic regardless of test order."""
    edgar_raw._LIMITER._last_request_monotonic = None


def _settings(
    *,
    user_agent: str | None = "TradePartner test-agent",
    cache_dir: Path | None = None,
    **edgar_kwargs: object,
) -> Settings:
    edgar_overrides: dict[str, object] = dict(edgar_kwargs)
    if cache_dir is not None:
        edgar_overrides["cache_dir"] = str(cache_dir)
    settings = Settings(_env_file=None, sec_edgar_user_agent=user_agent, edgar=edgar_overrides)
    # 1000 req/s (no real sleeps) is past the config's `le=10` (#1108): set it past
    # validation unless the test asks for its own rate.
    if "requests_per_second" in edgar_kwargs:
        return settings
    fast = settings.edgar.model_copy(update={"requests_per_second": 1000.0})
    return settings.model_copy(update={"edgar": fast})


def _mock_client(handler: _Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler))


def _status_sequence_handler(statuses: list[int]) -> tuple[_Handler, list[int]]:
    """A handler returning each of `statuses` in turn (repeating the last); the
    returned list records the status served on every call, for assertions."""
    served: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        status = statuses[min(len(served), len(statuses) - 1)]
        served.append(status)
        return httpx.Response(status, json={"status": status})

    return handler, served


# --- User-Agent --------------------------------------------------------


def test_user_agent_sent_on_company_tickers() -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, json={"ok": True})

    edgar_raw.company_tickers(settings=_settings(), client=_mock_client(handler))

    assert seen_headers[0]["User-Agent"] == "TradePartner test-agent"


def test_user_agent_sent_on_download_filing_file(tmp_path: Path) -> None:
    seen_headers: list[httpx.Headers] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_headers.append(request.headers)
        return httpx.Response(200, content=b"<xml>filing</xml>")

    edgar_raw.download_filing_file(
        "320193",
        "0000320193-24-000123",
        "primary_doc.xml",
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(handler),
    )

    assert seen_headers[0]["User-Agent"] == "TradePartner test-agent"


def test_user_agent_sent_on_the_range_request_for_sgml_header() -> None:
    seen_requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen_requests.append(request)
        return httpx.Response(206, text="SEC-HEADER\n")

    edgar_raw.filing_sgml_header(
        "320193", "0000320193-24-000123", settings=_settings(), client=_mock_client(handler)
    )

    assert seen_requests[0].headers["User-Agent"] == "TradePartner test-agent"
    assert seen_requests[0].headers["Range"] == "bytes=0-4095"


# --- throttle ------------------------------------------------------------


def test_rate_limiter_spaces_two_calls_at_least_the_configured_interval_apart(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    now = [0.0]
    sleeps: list[float] = []

    def fake_monotonic() -> float:
        return now[0]

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(edgar_raw.time, "monotonic", fake_monotonic)
    monkeypatch.setattr(edgar_raw.time, "sleep", fake_sleep)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json={"ok": True})

    settings = _settings(requests_per_second=2.0)  # 0.5s floor between requests
    client = _mock_client(handler)

    edgar_raw.company_tickers(settings=settings, client=client)
    edgar_raw.company_tickers(settings=settings, client=client)

    # First call: no prior request, no sleep. Second call: the fake clock
    # didn't advance during the (instant) mock request, so the limiter must
    # sleep off the full floor interval.
    assert sleeps == [pytest.approx(0.5)]


def test_rate_limiter_never_sleeps_past_one_interval_for_a_stamp_ahead_of_the_clock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3039: a stamp ahead of `time.monotonic()` (a clock another caller
    patched, or one that stepped back) waits one full interval, never the
    gap to the stamp: on CI a leaked fake stamp of ~1000 s against a fresh
    VM's uptime hung a fetch-pool test for 20 minutes under the lock."""
    now = [100.0]
    sleeps: list[float] = []

    def fake_sleep(seconds: float) -> None:
        sleeps.append(seconds)
        now[0] += seconds

    monkeypatch.setattr(edgar_raw.time, "monotonic", lambda: now[0])
    monkeypatch.setattr(edgar_raw.time, "sleep", fake_sleep)
    limiter = edgar_raw._RateLimiter()
    limiter._last_request_monotonic = 10_000.0

    limiter.wait(0.5)
    limiter.wait(0.5)

    # The first wait is one full interval (fail closed: never shorter); the
    # second paces off the first's own stamp, as before.
    assert sleeps == [pytest.approx(0.5), pytest.approx(0.5)]


# --- retry / backoff -------------------------------------------------------


@pytest.mark.parametrize("first_status", [403, 429, 500, 502, 503, 504])
def test_retryable_status_then_success_retries_once(
    monkeypatch: pytest.MonkeyPatch, first_status: int
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    handler, served = _status_sequence_handler([first_status, 200])

    payload = edgar_raw.company_tickers(settings=_settings(), client=_mock_client(handler))

    assert payload == {"status": 200}
    assert served == [first_status, 200]


def test_503_then_503_raises_once_retry_max_attempts_is_exhausted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    handler, served = _status_sequence_handler([503, 503])

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(
            settings=_settings(retry_max_attempts=2), client=_mock_client(handler)
        )

    assert served == [503, 503]


@pytest.mark.parametrize("status", [429, 503])
def test_capped_exponential_backoff_across_several_attempts(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    """Each retry's sleep doubles (`retry_backoff_seconds * 2 ** attempt`)
    until `retry_backoff_cap_seconds` caps it, and the request is retried up
    to `retry_max_attempts` times in total before the status is raised."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([status, status, status, status, 200])

    payload = edgar_raw.company_tickers(
        settings=_settings(
            retry_backoff_seconds=1.0,
            retry_backoff_cap_seconds=3.0,
            retry_max_attempts=5,
        ),
        client=_mock_client(handler),
    )

    assert payload == {"status": 200}
    assert served == [status, status, status, status, 200]
    # `time.sleep` also picks up the rate limiter's own (sub-millisecond,
    # real-clock) waits between requests; only the backoff sleeps matter here.
    backoff_sleeps = [s for s in slept if s > 0.5]
    assert backoff_sleeps == [
        pytest.approx(1.0),
        pytest.approx(2.0),
        pytest.approx(3.0),
        pytest.approx(3.0),
    ]


@pytest.mark.parametrize("status", [500, 502, 504])
def test_persistent_5xx_fails_after_retry_max_attempts(
    monkeypatch: pytest.MonkeyPatch, status: int
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    handler, served = _status_sequence_handler([status] * 10)

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(
            settings=_settings(retry_max_attempts=3), client=_mock_client(handler)
        )

    assert served == [status] * 3


def test_503_fails_after_retry_max_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    handler, served = _status_sequence_handler([503] * 10)

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(
            settings=_settings(retry_max_attempts=3), client=_mock_client(handler)
        )

    assert served == [503, 503, 503]


def test_403_waits_the_configured_rate_limit_wait_then_retries_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403, 200])

    payload = edgar_raw.company_tickers(
        settings=_settings(rate_limit_wait_seconds=600.0), client=_mock_client(handler)
    )

    assert payload == {"status": 200}
    assert served == [403, 200]
    backoff_sleeps = [s for s in slept if s > 0.5]
    assert backoff_sleeps == [pytest.approx(600.0)]


def test_403_then_403_fails_without_a_second_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    """A second `403` after the one wait-and-retry fails outright: SEC's
    block lifts only after the rate has stayed below the threshold for a
    while, so a second immediate retry cannot succeed and would only extend
    the block (research #572 P2)."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403, 403, 200])

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(
            settings=_settings(rate_limit_wait_seconds=600.0, retry_max_attempts=10),
            client=_mock_client(handler),
        )

    assert served == [403, 403]
    backoff_sleeps = [s for s in slept if s > 0.5]
    assert backoff_sleeps == [pytest.approx(600.0)]


def test_a_transport_error_is_retried_then_succeeds(monkeypatch: pytest.MonkeyPatch) -> None:
    """A dropped connection (or any other `httpx.TransportError`, e.g. a
    timeout) is retried through the same capped-exponential-backoff policy
    as `429`/`503` (research #572 P1)."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            raise httpx.ConnectError("connection refused")
        return httpx.Response(200, json={"status": 200})

    payload = edgar_raw.company_tickers(settings=_settings(), client=_mock_client(handler))

    assert payload == {"status": 200}
    assert calls["n"] == 2


def test_a_transport_error_raises_after_retry_max_attempts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        raise httpx.ReadTimeout("timed out")

    with pytest.raises(httpx.ReadTimeout):
        edgar_raw.company_tickers(
            settings=_settings(retry_max_attempts=3), client=_mock_client(handler)
        )

    assert calls["n"] == 3


def test_retry_after_header_honored_over_configured_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "7"})
        return httpx.Response(200, json={"ok": True})

    edgar_raw.company_tickers(
        settings=_settings(retry_backoff_seconds=1.0), client=_mock_client(handler)
    )

    # `time.sleep` also picks up the rate limiter's own (sub-millisecond,
    # real-clock) waits between the two requests; only the retry backoff
    # can plausibly be anywhere near the 7s `Retry-After` value.
    backoff_sleeps = [s for s in slept if s > 1.0]
    assert backoff_sleeps == [pytest.approx(7.0)]


@pytest.mark.parametrize("retry_after", ["nan", "inf", "1e9"])
def test_retry_after_rejects_non_finite_or_too_large_values(
    monkeypatch: pytest.MonkeyPatch, retry_after: str
) -> None:
    """A `nan`/`inf` `Retry-After` (non-finite) or one exceeding
    `edgar.max_retry_after_seconds` (`1e9` seconds is over 31 years) must
    raise instead of sleeping for it."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(503, headers={"Retry-After": retry_after})

    with pytest.raises(edgar_raw.RetryAfterTooLargeError):
        edgar_raw.company_tickers(settings=_settings(), client=_mock_client(handler))


def test_retry_after_within_the_cap_is_still_honored(monkeypatch: pytest.MonkeyPatch) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(503, headers={"Retry-After": "100"})
        return httpx.Response(200, json={"ok": True})

    edgar_raw.company_tickers(
        settings=_settings(max_retry_after_seconds=120.0), client=_mock_client(handler)
    )

    backoff_sleeps = [s for s in slept if s > 1.0]
    assert backoff_sleeps == [pytest.approx(100.0)]


def test_retry_after_unparseable_falls_back_to_configured_backoff(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            # RFC 9110's HTTP-date form: valid per spec, just not a number.
            return httpx.Response(503, headers={"Retry-After": "Wed, 21 Oct 2026 07:28:00 GMT"})
        return httpx.Response(200, json={"ok": True})

    edgar_raw.company_tickers(
        settings=_settings(retry_backoff_seconds=2.5), client=_mock_client(handler)
    )

    backoff_sleeps = [s for s in slept if s > 1.0]
    assert backoff_sleeps == [pytest.approx(2.5)]


# --- credentials -------------------------------------------------------


def test_edgar_credentials_error_when_user_agent_missing() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made without a User-Agent")

    with pytest.raises(edgar_raw.EdgarCredentialsError):
        edgar_raw.company_tickers(settings=_settings(user_agent=None), client=_mock_client(handler))


def test_edgar_credentials_error_when_user_agent_blank() -> None:
    with pytest.raises(edgar_raw.EdgarCredentialsError):
        edgar_raw.company_tickers(settings=_settings(user_agent="   "))


# --- path safety ---------------------------------------------------------


def test_download_filing_file_rejects_path_traversal(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an unsafe filename")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            "0000320193-24-000123",
            "../../../../etc/passwd",
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(handler),
        )


def test_download_filing_file_rejects_absolute_filename(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an unsafe filename")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            "0000320193-24-000123",
            "/etc/passwd",
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(handler),
        )


def test_download_filing_file_rejects_invalid_accession(tmp_path: Path) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an invalid accession")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            "not-a-real-accession",
            "primary_doc.xml",
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(handler),
        )


def test_filing_sgml_header_rejects_invalid_accession() -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an invalid accession")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.filing_sgml_header(
            "320193", "not-a-real-accession", settings=_settings(), client=_mock_client(handler)
        )


def test_download_filing_file_creates_nested_subdirectory(tmp_path: Path) -> None:
    """EDGAR's `primaryDocument` can be nested (e.g. an XSL-rendered view path)."""

    def handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, content=b"<xml>rendered</xml>")

    dest = edgar_raw.download_filing_file(
        "320193",
        "0000320193-24-000123",
        "xslF25X02/primary_doc.xml",
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(handler),
    )

    expected = (
        tmp_path / "320193" / "000032019324000123" / "xslF25X02" / "primary_doc.xml"
    ).resolve()
    assert dest == expected
    assert dest.read_bytes() == b"<xml>rendered</xml>"


@pytest.mark.parametrize(
    "accession",
    [
        "not-a-real-accession",
        "0000320193-24-0001234",  # one digit too many in the last group
        "0000320193-24-000123\n0000320193-24-000123",  # embedded newline
        "0000320193-24-000123 ",  # trailing space
    ],
)
def test_download_filing_file_rejects_accession_via_fullmatch(
    tmp_path: Path, accession: str
) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an invalid accession")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            accession,
            "primary_doc.xml",
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(handler),
        )


@pytest.mark.parametrize(
    "filename",
    [
        "",  # empty
        "/",  # no real segment
        "a/.",  # final segment is "."
        ".",  # final (only) segment is "."
        "a/../b",  # ".." segment
        "primary?doc.xml",  # forbidden char: ?
        "primary#doc.xml",  # forbidden char: #
        "a\\b",  # forbidden char: backslash
    ],
)
def test_download_filing_file_rejects_unsafe_filenames(tmp_path: Path, filename: str) -> None:
    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an unsafe filename")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            "0000320193-24-000123",
            filename,
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(handler),
        )


# --- the file cache (T11b) --------------------------------------------------


def test_a_traversal_filename_raises_even_when_a_file_sits_at_its_target(tmp_path: Path) -> None:
    """Validation runs before the present-file early return."""
    cache = tmp_path / "cache"
    (tmp_path / "secret.txt").write_text("not for you")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("no request should be made for an unsafe filename")

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.download_filing_file(
            "320193",
            "0000320193-24-000123",
            "../../../secret.txt",
            settings=_settings(cache_dir=cache),
            client=_mock_client(handler),
        )


def test_a_present_file_is_returned_without_a_request(tmp_path: Path) -> None:
    settings = _settings(cache_dir=tmp_path)
    path = edgar_raw.cached_filing_path(
        "320193", "0000320193-24-000123", "a.htm", settings=settings
    )
    path.parent.mkdir(parents=True)
    path.write_bytes(b"cached")

    def handler(request: httpx.Request) -> httpx.Response:
        raise AssertionError("a cached filing file must not be fetched again")

    got = edgar_raw.download_filing_file(
        "320193", "0000320193-24-000123", "a.htm", settings=settings, client=_mock_client(handler)
    )
    assert got == path and got.read_bytes() == b"cached"


def test_cached_filing_path_is_pure_and_validates(tmp_path: Path) -> None:
    settings = _settings(cache_dir=tmp_path)
    path = edgar_raw.cached_filing_path(
        "320193", "0000320193-24-000123", "a.htm", settings=settings
    )
    assert path == (tmp_path / "320193" / "000032019324000123" / "a.htm").resolve()
    assert not path.parent.exists()
    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.cached_filing_path("320193", "bad", "a.htm", settings=settings)


def test_a_download_replaces_a_temp_file_atomically(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    replaced: list[tuple[Path, Path]] = []
    real_replace = edgar_raw.os.replace

    def spy(src: str, dst: Path) -> None:
        assert Path(src).exists() and not Path(dst).exists()
        replaced.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(edgar_raw.os, "replace", spy)
    dest = edgar_raw.download_filing_file(
        "320193",
        "0000320193-24-000123",
        "a.htm",
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(lambda request: httpx.Response(200, content=b"body")),
    )
    [(src, dst)] = replaced
    assert dst == dest and src.parent == dest.parent and src != dest
    assert dest.read_bytes() == b"body"
    assert list(dest.parent.iterdir()) == [dest]


@pytest.mark.parametrize(
    ("fetch", "url_tail", "name"),
    [
        (edgar_raw.bulk_submissions, "bulkdata/submissions.zip", "submissions.zip"),
        (edgar_raw.bulk_company_facts, "xbrl/companyfacts.zip", "companyfacts.zip"),
    ],
)
def test_bulk_zips_stream_into_the_cache_dir_after_one_retry(
    tmp_path: Path, fetch: Callable[..., Path], url_tail: str, name: str
) -> None:
    served: list[str] = []
    zip_bytes = _valid_zip_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(str(request.url))
        assert request.headers["User-Agent"] == "TradePartner test-agent"
        if len(served) == 1:
            return httpx.Response(503)
        return httpx.Response(200, content=zip_bytes)

    path = fetch(
        settings=_settings(cache_dir=tmp_path, retry_backoff_seconds=0.001),
        client=_mock_client(handler),
    )
    assert path == tmp_path / "bulk" / name and path.read_bytes() == zip_bytes
    assert len(served) == 2 and served[0].endswith(url_tail)
    assert [p.name for p in path.parent.iterdir()] == [name]


def test_a_failed_bulk_download_leaves_no_file(tmp_path: Path) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(404)),
        )
    assert list((tmp_path / "bulk").iterdir()) == []


class _BrokenStream(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"PK first chunk"
        raise httpx.ReadError("connection reset mid-stream")


def test_a_bulk_download_failing_mid_stream_keeps_the_previous_zip(tmp_path: Path) -> None:
    """`retry_max_attempts=1` disables the (unrelated) transport-error
    retry, so this stays a test of atomicity: a failure mid-write must
    never touch the previously cached zip."""
    previous = tmp_path / "bulk" / "submissions.zip"
    previous.parent.mkdir()
    previous.write_bytes(b"yesterday's zip")
    with pytest.raises(httpx.ReadError):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path, retry_max_attempts=1),
            client=_mock_client(lambda request: httpx.Response(200, stream=_BrokenStream())),
        )
    assert previous.read_bytes() == b"yesterday's zip"
    assert list(previous.parent.iterdir()) == [previous]


def test_a_corrupt_zip_is_redownloaded_once_then_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A truncated/corrupt zip (one that fails to open) is re-downloaded
    once automatically, without the caller seeing an error (research #572
    P10)."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    served: list[bytes] = []
    good_zip = _valid_zip_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        body = b"not actually a zip" if len(served) == 0 else good_zip
        served.append(body)
        return httpx.Response(200, content=body)

    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )

    assert len(served) == 2
    assert path.read_bytes() == good_zip


def test_a_zip_still_corrupt_after_one_redownload_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A second corrupt download is not retried again, and is not handed
    back to the caller either: it raises `BadZipFile` naming the file
    (research #572 P10, "re-download once, then fail"), rather than this
    client looping forever against a source that keeps failing or a later
    caller consuming a damaged file (#554 quant-auditor NIT)."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    served: list[bytes] = []

    def handler(request: httpx.Request) -> httpx.Response:
        body = b"not a zip, attempt 1" if len(served) == 0 else b"not a zip, attempt 2"
        served.append(body)
        return httpx.Response(200, content=body)

    with pytest.raises(zipfile.BadZipFile, match="still corrupt after one re-download"):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
        )

    assert len(served) == 2


_MEMBER = "a.txt"
# `ZipFile.writestr` writes a 30-byte local header plus the member's name
# before its data (no extra field), so the member's data starts here.
_MEMBER_DATA_OFFSET = 30 + len(_MEMBER)


def _deflated_zip_with_damaged_compressed_data() -> bytes:
    """A real `ZIP_DEFLATED` zip (as SEC's bulk and FSN zips are) with an
    intact central directory but 40 flipped bytes in the middle of its
    member's compressed data: opening succeeds, and reading the member
    raises `zlib.error` (not `BadZipFile`), which `testzip()` does not
    catch (#554 quant-auditor pass 1, SHOULD FIX)."""
    rng = random.Random(0)
    content = " ".join(f"w{rng.randint(0, 500)}" for _ in range(4000)).encode()
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_DEFLATED) as archive:
        archive.writestr(_MEMBER, content)
    damaged = bytearray(buffer.getvalue())
    compress_size = zipfile.ZipFile(io.BytesIO(bytes(damaged))).getinfo(_MEMBER).compress_size
    middle = _MEMBER_DATA_OFFSET + compress_size // 2
    for i in range(middle, middle + 40):
        damaged[i] ^= 0xFF
    return bytes(damaged)


def _stored_zip_failing_its_crc() -> bytes:
    """A `ZIP_STORED` zip whose member's bytes were changed after writing
    (same length, central directory intact): it opens and reads, and only
    the CRC check (`testzip()` naming the member) catches it."""
    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w", compression=zipfile.ZIP_STORED) as archive:
        archive.writestr(_MEMBER, b"hello world" * 10)
    damaged = bytearray(buffer.getvalue())
    damaged[_MEMBER_DATA_OFFSET + 3] ^= 0xFF
    return bytes(damaged)


def test_damaged_deflate_data_raises_zlib_error_not_bad_zip_file() -> None:
    """Guards the fixture: the deflate case must reach the `zlib.error`
    branch, not the `BadZipFile` one the other corrupt-zip tests cover."""
    archive = zipfile.ZipFile(io.BytesIO(_deflated_zip_with_damaged_compressed_data()))
    with pytest.raises(zlib.error):
        archive.testzip()
    stored = zipfile.ZipFile(io.BytesIO(_stored_zip_failing_its_crc()))
    assert stored.testzip() == _MEMBER


@pytest.mark.parametrize(
    "corrupt_body",
    [_deflated_zip_with_damaged_compressed_data(), _stored_zip_failing_its_crc()],
    ids=["deflate-stream-damaged", "stored-member-crc-mismatch"],
)
def test_a_zip_damaged_mid_body_is_redownloaded_once_then_used(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, corrupt_body: bytes
) -> None:
    """A zip that opens but whose member data is damaged (a deflate error
    or a CRC mismatch) is re-downloaded once, like one that fails to open."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    served: list[bytes] = []
    good_zip = _valid_zip_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        body = corrupt_body if len(served) == 0 else good_zip
        served.append(body)
        return httpx.Response(200, content=body)

    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )

    assert len(served) == 2
    assert path.read_bytes() == good_zip


# --- the stream path's retry policy (#554 quant-auditor pass 1) ----------


def test_a_bulk_download_403_then_403_waits_once_then_raises(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403, 403, 200])

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.bulk_submissions(
            settings=_settings(
                cache_dir=tmp_path, rate_limit_wait_seconds=600.0, retry_max_attempts=10
            ),
            client=_mock_client(handler),
        )

    assert served == [403, 403]
    assert [s for s in slept if s > 0.5] == [pytest.approx(600.0)]
    assert list((tmp_path / "bulk").iterdir()) == []


def test_a_bulk_download_503_raises_after_retry_max_attempts(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    handler, served = _status_sequence_handler([503])

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path, retry_max_attempts=3),
            client=_mock_client(handler),
        )

    assert served == [503, 503, 503]


def test_a_bulk_download_dropped_mid_stream_is_retried_and_replaces_the_previous_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A `ReadError` mid-body is retried; the previous zip is replaced only
    by the complete download, and no temp file is left behind."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    previous = tmp_path / "bulk" / "submissions.zip"
    previous.parent.mkdir()
    previous.write_bytes(b"yesterday's zip")
    good_zip = _valid_zip_bytes()
    calls = {"n": 0}

    def handler(request: httpx.Request) -> httpx.Response:
        calls["n"] += 1
        if calls["n"] == 1:
            return httpx.Response(200, stream=_BrokenStream())
        return httpx.Response(200, content=good_zip)

    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )

    assert calls["n"] == 2
    assert path == previous and path.read_bytes() == good_zip
    assert list(previous.parent.iterdir()) == [previous]


# --- FSN data sets (T11c) -----------------------------------------------

_FSN_PAGE_HTML = """
<html><body>
<a href="/files/dera/data/financial-statement-notes-data-sets/2015q1_notes.zip">2015q1</a>
<a href="/files/dera/data/financial-statement-notes-data-sets/2026_02_notes.zip">2026_02</a>
<a href="/files/dera/data/financial-statement-notes-data-sets/2025_10_notes.zip">2025_10</a>
</body></html>
"""


def test_fsn_periods_oldest_first() -> None:
    periods = edgar_raw.fsn_periods(
        settings=_settings(),
        client=_mock_client(lambda request: httpx.Response(200, content=_FSN_PAGE_HTML)),
    )
    assert periods == ["2015q1", "2025_10", "2026_02"]


def test_fsn_periods_raises_when_page_has_no_matches() -> None:
    with pytest.raises(ValueError, match="no FSN periods"):
        edgar_raw.fsn_periods(
            settings=_settings(),
            client=_mock_client(lambda request: httpx.Response(200, content="<html></html>")),
        )


def test_fsn_zip_streams_into_the_fsn_cache_dir_and_returns_headers(tmp_path: Path) -> None:
    zip_bytes = _valid_zip_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        assert str(request.url).endswith("2025_10_notes.zip")
        assert request.headers["User-Agent"] == "TradePartner test-agent"
        return httpx.Response(
            200, content=zip_bytes, headers={"ETag": '"abc"', "Content-Length": str(len(zip_bytes))}
        )

    path, headers = edgar_raw.fsn_zip(
        "2025_10", settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )
    assert path == tmp_path / "fsn" / "2025_10_notes.zip"
    assert path.read_bytes() == zip_bytes
    assert headers["ETag"] == '"abc"'


def test_fsn_periods_break_ties_deterministically() -> None:
    """During an SEC roll-up the page can list a quarter and its months
    together: the quarter sorts at its first month, before its months, so
    "first extracted" never depends on set order."""
    page = "".join(
        f'<a href="/files/dera/data/financial-statement-notes-data-sets/{p}_notes.zip">x</a>'
        for p in ("2015_03", "2015_01", "2015q1", "2014q4", "2015_13", "2015_00")
    )
    periods = edgar_raw.fsn_periods(
        settings=_settings(),
        client=_mock_client(lambda request: httpx.Response(200, content=page)),
    )
    assert periods == ["2014q4", "2015q1", "2015_01", "2015_03"]  # months 00 and 13 are not periods


@pytest.mark.parametrize("period", ["../../x", "2025_10/../../x", "2025-10", "2025_13", ""])
def test_fsn_fetches_refuse_a_malformed_period(tmp_path: Path, period: str) -> None:
    client = _mock_client(lambda request: pytest.fail("no request for a bad period"))
    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.fsn_zip(period, settings=_settings(cache_dir=tmp_path), client=client)
    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.fsn_validators(period, settings=_settings(), client=client)
    assert not list(tmp_path.rglob("*"))


def test_fsn_zip_404_propagates(tmp_path: Path) -> None:
    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.fsn_zip(
            "2099_01",
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(404)),
        )


def test_fsn_validators_sends_a_plain_head() -> None:
    seen: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request.method)
        assert request.headers["User-Agent"] == "TradePartner test-agent"
        return httpx.Response(200, headers={"Last-Modified": "Wed, 01 Oct 2025 00:00:00 GMT"})

    headers = edgar_raw.fsn_validators(
        "2025_10", settings=_settings(), client=_mock_client(handler)
    )
    assert seen == ["HEAD"]
    assert headers["Last-Modified"] == "Wed, 01 Oct 2025 00:00:00 GMT"


def test_fsn_validators_retries_once_on_a_rate_limit_status() -> None:
    served: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(1)
        if len(served) == 1:
            return httpx.Response(503)
        return httpx.Response(200, headers={"ETag": '"x"'})

    headers = edgar_raw.fsn_validators(
        "2025_10",
        settings=_settings(retry_backoff_seconds=0.001),
        client=_mock_client(handler),
    )
    assert len(served) == 2
    assert headers["ETag"] == '"x"'


# --- #761: zip checked before it replaces the cache; per-run block; 429 block ---


def test_a_zip_still_corrupt_after_one_redownload_keeps_the_previous_zip(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Each streamed zip is checked in its temp file, before `os.replace`:
    two corrupt downloads raise `BadZipFile` and leave the previous good
    zip in place, with no temp file behind (#761 item 1)."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    previous = tmp_path / "bulk" / "submissions.zip"
    previous.parent.mkdir()
    yesterdays_zip = _valid_zip_bytes(content=b"yesterday")
    previous.write_bytes(yesterdays_zip)

    with pytest.raises(zipfile.BadZipFile, match="still corrupt after one re-download"):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(200, content=b"not a zip")),
        )

    assert previous.read_bytes() == yesterdays_zip
    assert list(previous.parent.iterdir()) == [previous]


def test_a_corrupt_zip_never_replaces_the_previous_zip_even_briefly(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Only the good second download is moved over `dest`: the corrupt first
    one is never `os.replace`d onto it (#761 item 1)."""
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    replaced_with: list[bytes] = []
    real_replace = edgar_raw.os.replace

    def recording_replace(src: str | Path, dst: str | Path) -> None:
        replaced_with.append(Path(src).read_bytes())
        real_replace(src, dst)

    monkeypatch.setattr(edgar_raw.os, "replace", recording_replace)
    good_zip = _valid_zip_bytes()
    served: list[int] = []

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(1)
        return httpx.Response(200, content=b"not a zip" if len(served) == 1 else good_zip)

    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )

    assert replaced_with == [good_zip]
    assert path.read_bytes() == good_zip
    assert list(path.parent.iterdir()) == [path]


def test_a_persistent_403_is_waited_out_once_per_run_not_once_per_request(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A `403` that outlasts its one wait (e.g. a refused User-Agent) makes
    every later `403` in the process fail at once, without another
    `edgar.rate_limit_wait_seconds` wait: `fsn_validators` over many cached
    periods would otherwise wait 10 minutes per period (#761 item 2)."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403])
    settings = _settings(rate_limit_wait_seconds=600.0)
    client = _mock_client(handler)

    for period in ("2025_08", "2025_09", "2025_10"):
        with pytest.raises(httpx.HTTPStatusError):
            edgar_raw.fsn_validators(period, settings=settings, client=client)

    assert served == [403, 403, 403, 403]
    assert [s for s in slept if s > 0.5] == [pytest.approx(600.0)]


def test_a_success_ends_the_block_so_a_later_403_is_waited_out_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The fail-fast lasts only while the block does: once any request
    succeeds, a later `403` gets its own wait again (#761 item 2)."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403, 403, 200, 403, 200])
    settings = _settings(rate_limit_wait_seconds=600.0)
    client = _mock_client(handler)

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(settings=settings, client=client)
    assert edgar_raw.company_tickers(settings=settings, client=client) == {"status": 200}
    assert edgar_raw.company_tickers(settings=settings, client=client) == {"status": 200}

    assert served == [403, 403, 200, 403, 200]
    assert [s for s in slept if s > 0.5] == [pytest.approx(600.0), pytest.approx(600.0)]


def test_a_429_past_its_backoff_is_waited_out_as_a_block_then_retried_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """SEC may signal its block with a `429` (research #572 P2): once the
    backoff attempts are used up, a `429` gets the same one
    `edgar.rate_limit_wait_seconds` wait and one retry as a `403` (#761
    item 3)."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([429, 429, 429, 200])

    payload = edgar_raw.company_tickers(
        settings=_settings(
            retry_max_attempts=3, retry_backoff_seconds=1.0, rate_limit_wait_seconds=600.0
        ),
        client=_mock_client(handler),
    )

    assert payload == {"status": 200}
    assert served == [429, 429, 429, 200]
    assert [s for s in slept if s > 0.5] == [
        pytest.approx(1.0),
        pytest.approx(2.0),
        pytest.approx(600.0),
    ]


def test_a_429_that_outlasts_the_block_wait_fails_without_a_second_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([429] * 10)

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(
            settings=_settings(
                retry_max_attempts=3, retry_backoff_seconds=1.0, rate_limit_wait_seconds=600.0
            ),
            client=_mock_client(handler),
        )

    assert served == [429, 429, 429, 429]
    assert [s for s in slept if s > 0.5] == [
        pytest.approx(1.0),
        pytest.approx(2.0),
        pytest.approx(600.0),
    ]


# --- the block's cooldown holds every send (#3205) ----------------------


def _waiting_out_a_block(
    monkeypatch: pytest.MonkeyPatch, during_wait: Callable[[], None]
) -> list[float]:
    """Fake clock: `time.sleep` records each sleep and, inside the one
    `edgar.rate_limit_wait_seconds` wait (600 s), runs `during_wait`, the
    other workers acting while the first request waits the block out."""
    slept: list[float] = []

    def fake_sleep(seconds: float) -> None:
        slept.append(seconds)
        if seconds == pytest.approx(600.0):
            during_wait()

    monkeypatch.setattr(edgar_raw.time, "sleep", fake_sleep)
    return slept


def test_a_block_one_worker_waits_out_stops_every_other_workers_next_send(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    """#3205: while one request waits a `403` out, every other worker's next
    send, through each send loop (`_get`, the streamed `GET`, the bounded
    document `GET`, the document head), fails as a block (a `403`) and sends nothing; the
    waiting request's own retry is still sent, and sends resume after it."""
    settings = _settings(rate_limit_wait_seconds=600.0, cache_dir=tmp_path)
    others_sent: list[str] = []
    others = _mock_client(
        lambda request: others_sent.append(str(request.url)) or httpx.Response(200, json={})
    )
    refused: list[int] = []

    def send_from(name: str) -> None:
        sends: dict[str, Callable[[], object]] = {
            "get": lambda: edgar_raw.company_tickers(settings=settings, client=others),
            "stream": lambda: edgar_raw._stream_to_with_headers(
                "https://www.sec.gov/x.zip", tmp_path / "x.zip", settings=settings, client=others
            ),
            "bounded": lambda: edgar_raw._bounded_get(
                "https://www.sec.gov/x.htm", max_bytes=100, settings=settings, client=others
            ),
            "head": lambda: edgar_raw.filing_document_head(
                "320193",
                "0000320193-24-000123",
                "a.htm",
                max_bytes=100,
                settings=settings,
                client=others,
            ),
        }
        try:
            sends[name]()
        except httpx.HTTPStatusError as error:
            refused.append(error.response.status_code)

    def other_workers() -> None:
        workers = [
            threading.Thread(target=send_from, args=(name,))
            for name in ("get", "stream", "bounded", "head")
        ]
        for worker in workers:
            worker.start()
        for worker in workers:
            worker.join(5)

    slept = _waiting_out_a_block(monkeypatch, other_workers)
    handler, served = _status_sequence_handler([403, 200])

    assert edgar_raw.company_tickers(settings=settings, client=_mock_client(handler)) == {
        "status": 200
    }

    assert served == [403, 200]  # the waiting request's retry is sent
    assert others_sent == [] and refused == [403, 403, 403, 403]
    assert [s for s in slept if s > 0.5] == [pytest.approx(600.0)]
    assert not edgar_raw.rate_limit_blocked()
    assert edgar_raw.company_tickers(settings=settings, client=others) == {}
    assert len(others_sent) == 1


def test_a_success_during_the_blocks_wait_does_not_clear_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3205: a response sent before the block and answered during its wait
    (here a `200`, and a `304`'s direct clear) leaves the block set: the
    next send is still refused, and only the wait's end lets sends go."""
    settings = _settings(rate_limit_wait_seconds=600.0)
    others_sent: list[str] = []
    others = _mock_client(
        lambda request: others_sent.append(str(request.url)) or httpx.Response(200, json={})
    )
    seen: dict[str, object] = {}

    def in_flight_success() -> None:
        request = httpx.Request("GET", "https://www.sec.gov/y")
        policy = edgar_raw._RetryPolicy(settings)
        seen["retried"] = policy.retry_after_response(httpx.Response(200, request=request))
        edgar_raw._RATE_LIMIT_BLOCK.clear()  # a 304's own clear (bulk / quarterly paths)
        seen["blocked"] = edgar_raw.rate_limit_blocked()
        try:
            edgar_raw.company_tickers(settings=settings, client=others)
        except httpx.HTTPStatusError as error:
            seen["refused"] = error.response.status_code

    _waiting_out_a_block(monkeypatch, in_flight_success)
    handler, served = _status_sequence_handler([403, 200])

    assert edgar_raw.company_tickers(settings=settings, client=_mock_client(handler)) == {
        "status": 200
    }

    assert seen == {"retried": False, "blocked": True, "refused": 403}
    assert others_sent == [] and served == [403, 200]
    assert not edgar_raw.rate_limit_blocked()


def test_a_block_that_outlasts_its_wait_ends_the_cooldown_but_stays_set(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """#3205 keeps #761's behaviour: a second `403` after the wait fails, the
    cooldown is over (the next request is sent, not refused) and its `403`
    fails at once without another wait; its success clears the block."""
    slept: list[float] = []
    monkeypatch.setattr(edgar_raw.time, "sleep", slept.append)
    handler, served = _status_sequence_handler([403, 403, 403, 200])
    settings = _settings(rate_limit_wait_seconds=600.0)
    client = _mock_client(handler)

    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(settings=settings, client=client)
    assert edgar_raw.rate_limit_blocked()
    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.company_tickers(settings=settings, client=client)
    assert edgar_raw.company_tickers(settings=settings, client=client) == {"status": 200}

    assert served == [403, 403, 403, 200]
    assert [s for s in slept if s > 0.5] == [pytest.approx(600.0)]
    assert not edgar_raw.rate_limit_blocked()


def test_valid_zip_bytes_is_byte_identical_across_separate_calls() -> None:
    """Regression (#1126): two calls with the same args must be byte-identical
    regardless of wall-clock time, or any test comparing their output (like the one
    below) is flaky by construction. Fails before the `date_time` fix whenever the
    two calls straddle a 2-second clock tick; a fixed `date_time` makes that
    impossible to observe either way."""
    assert _valid_zip_bytes("CIK0000000001.json", b"{}") == _valid_zip_bytes(
        "CIK0000000001.json", b"{}"
    )


# --- reuse_cached (#660, T77a) ------------------------------------------------


def _refuse(request: httpx.Request) -> httpx.Response:
    pytest.fail(f"no request expected, got {request.url}")


def test_reuse_cached_returns_the_cached_companyfacts_zip_with_no_request(
    tmp_path: Path,
) -> None:
    cached = tmp_path / "bulk" / "companyfacts.zip"
    cached.parent.mkdir()
    cached.write_bytes(_valid_zip_bytes("CIK0000000001.json", b"{}"))
    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(_refuse), reuse_cached=True
    )
    assert path == cached and path.read_bytes() == _valid_zip_bytes("CIK0000000001.json", b"{}")


@pytest.mark.parametrize("body", [b"not a zip", None])
def test_reuse_cached_raises_on_a_file_that_does_not_open_as_a_zip(
    tmp_path: Path, body: bytes | None
) -> None:
    """A damaged file, or none at all, raises: never a silent download."""
    if body is not None:
        (tmp_path / "bulk").mkdir()
        (tmp_path / "bulk" / "companyfacts.zip").write_bytes(body)
    with pytest.raises(zipfile.BadZipFile, match="reuse_cached"):
        edgar_raw.bulk_company_facts(
            settings=_settings(cache_dir=tmp_path), client=_mock_client(_refuse), reuse_cached=True
        )


def test_without_reuse_cached_the_bulk_file_is_requested_over_a_cached_one(
    tmp_path: Path,
) -> None:
    (tmp_path / "bulk").mkdir()
    (tmp_path / "bulk" / "companyfacts.zip").write_bytes(_valid_zip_bytes("old.json"))
    served: list[str] = []
    fresh = _valid_zip_bytes("new.json")

    def handler(request: httpx.Request) -> httpx.Response:
        served.append(str(request.url))
        return httpx.Response(200, content=fresh)

    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )
    assert len(served) == 1 and path.read_bytes() == fresh


# --- conditional GET for the nightly bulk zips (#2594) -------------------------

_BULK_FETCHES = [
    pytest.param(edgar_raw.bulk_submissions, "submissions.zip", id="submissions"),
    pytest.param(edgar_raw.bulk_company_facts, "companyfacts.zip", id="companyfacts"),
]
_LAST_MODIFIED = "Wed, 28 Oct 2026 07:12:00 GMT"
_ETAG = '"abc123"'


def _seed_cached_bulk(
    tmp_path: Path, name: str, *, sidecar: dict[str, object] | None
) -> tuple[Path, bytes]:
    """A cached bulk zip and, unless `sidecar` is `None`, its validators sidecar."""
    cached = tmp_path / "bulk" / name
    cached.parent.mkdir()
    body = _valid_zip_bytes("old.json")
    cached.write_bytes(body)
    if sidecar is not None:
        stat = cached.stat()
        payload = {"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, **sidecar}
        edgar_raw._validators_path(cached).write_text(json.dumps(payload))
    return cached, body


@pytest.mark.parametrize(("fetch", "name"), _BULK_FETCHES)
def test_a_304_keeps_the_cached_bulk_zip_with_no_rewrite(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fetch: Callable[..., Path], name: str
) -> None:
    cached, body = _seed_cached_bulk(
        tmp_path, name, sidecar={"last_modified": _LAST_MODIFIED, "etag": _ETAG}
    )
    sidecar_before = edgar_raw._validators_path(cached).read_bytes()
    mtime = cached.stat().st_mtime_ns
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(304)

    def no_replace(src: str, dst: Path) -> None:
        pytest.fail(f"a 304 must not rewrite anything: {src} -> {dst}")

    monkeypatch.setattr(edgar_raw.os, "replace", no_replace)
    path = fetch(settings=_settings(cache_dir=tmp_path), client=_mock_client(handler))

    [request] = seen
    assert request.headers["If-Modified-Since"] == _LAST_MODIFIED
    assert request.headers["If-None-Match"] == _ETAG
    assert path == cached and cached.read_bytes() == body
    assert cached.stat().st_mtime_ns == mtime
    assert edgar_raw._validators_path(cached).read_bytes() == sidecar_before
    assert sorted(p.name for p in cached.parent.iterdir()) == sorted(
        [name, edgar_raw._validators_path(cached).name]
    )


@pytest.mark.parametrize(("fetch", "name"), _BULK_FETCHES)
def test_a_200_replaces_the_bulk_zip_atomically_and_records_its_validators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, fetch: Callable[..., Path], name: str
) -> None:
    cached, _old = _seed_cached_bulk(tmp_path, name, sidecar={"last_modified": _LAST_MODIFIED})
    fresh = _valid_zip_bytes("new.json")
    replaced: list[tuple[Path, Path]] = []
    real_replace = edgar_raw.os.replace

    def spy(src: str, dst: Path) -> None:
        replaced.append((Path(src), Path(dst)))
        real_replace(src, dst)

    monkeypatch.setattr(edgar_raw.os, "replace", spy)
    new_modified = "Thu, 29 Oct 2026 07:12:00 GMT"
    path = fetch(
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(
            lambda request: httpx.Response(
                200, content=fresh, headers={"Last-Modified": new_modified, "ETag": '"n2"'}
            )
        ),
    )
    assert path == cached and cached.read_bytes() == fresh
    # The zip itself arrives through a temp file beside it, never written in place.
    zip_moves = [(src, dst) for src, dst in replaced if dst == cached]
    assert len(zip_moves) == 1 and zip_moves[0][0].parent == cached.parent
    assert json.loads(edgar_raw._validators_path(cached).read_text()) == {
        "size": len(fresh),
        "mtime_ns": cached.stat().st_mtime_ns,
        "last_modified": new_modified,
        "etag": '"n2"',
    }
    assert sorted(p.name for p in cached.parent.iterdir()) == sorted(
        [name, edgar_raw._validators_path(cached).name]
    )


@pytest.mark.parametrize(("fetch", "name"), _BULK_FETCHES)
def test_a_conditional_200_failing_mid_stream_keeps_the_zip_and_its_validators(
    tmp_path: Path, fetch: Callable[..., Path], name: str
) -> None:
    cached, body = _seed_cached_bulk(tmp_path, name, sidecar={"etag": _ETAG})
    sidecar_before = edgar_raw._validators_path(cached).read_bytes()
    with pytest.raises(httpx.ReadError):
        fetch(
            settings=_settings(cache_dir=tmp_path, retry_max_attempts=1),
            client=_mock_client(lambda request: httpx.Response(200, stream=_BrokenStream())),
        )
    assert cached.read_bytes() == body
    assert edgar_raw._validators_path(cached).read_bytes() == sidecar_before
    assert sorted(p.name for p in cached.parent.iterdir()) == sorted(
        [name, edgar_raw._validators_path(cached).name]
    )


def test_a_conditional_200_that_stays_corrupt_keeps_the_zip_and_its_validators(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda _seconds: None)
    cached, body = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    sidecar_before = edgar_raw._validators_path(cached).read_bytes()
    with pytest.raises(zipfile.BadZipFile):
        edgar_raw.bulk_company_facts(
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(200, content=b"not a zip")),
        )
    assert cached.read_bytes() == body
    assert edgar_raw._validators_path(cached).read_bytes() == sidecar_before


@pytest.mark.parametrize(
    "sidecar",
    [
        pytest.param(None, id="no-sidecar"),
        pytest.param("not json", id="unreadable"),
        pytest.param({"size": 1, "etag": _ETAG}, id="size-mismatch"),
        pytest.param({"etag": ""}, id="blank-validator"),
        pytest.param({}, id="no-validator"),
    ],
)
def test_without_a_usable_validator_the_bulk_zip_is_fetched_unconditionally(
    tmp_path: Path, sidecar: dict[str, object] | str | None
) -> None:
    cached = tmp_path / "bulk" / "companyfacts.zip"
    cached.parent.mkdir()
    cached.write_bytes(_valid_zip_bytes("old.json"))
    if isinstance(sidecar, str):
        edgar_raw._validators_path(cached).write_text(sidecar)
    elif sidecar is not None:
        stat = cached.stat()
        edgar_raw._validators_path(cached).write_text(
            json.dumps({"size": stat.st_size, "mtime_ns": stat.st_mtime_ns, **sidecar})
        )
    seen: list[httpx.Request] = []
    fresh = _valid_zip_bytes("new.json")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=fresh)

    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )
    [request] = seen
    assert "If-Modified-Since" not in request.headers and "If-None-Match" not in request.headers
    assert path.read_bytes() == fresh
    # A 200 with no validators leaves no sidecar behind to send next time.
    assert [p.name for p in cached.parent.iterdir()] == ["companyfacts.zip"]


def test_a_sidecar_with_no_cached_zip_sends_no_conditional_request(tmp_path: Path) -> None:
    (tmp_path / "bulk").mkdir()
    sidecar = edgar_raw._validators_path(tmp_path / "bulk" / "submissions.zip")
    sidecar.write_text(json.dumps({"size": 10, "etag": _ETAG}))
    seen: list[httpx.Request] = []
    fresh = _valid_zip_bytes()

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=fresh)

    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )
    [request] = seen
    assert "If-None-Match" not in request.headers and path.read_bytes() == fresh


def test_an_unasked_304_still_raises(tmp_path: Path) -> None:
    """A 304 to a request that sent no validator is not a cache hit: there is no
    cached copy it can refer to, so it fails as any other unexpected status."""
    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.bulk_submissions(
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(304)),
        )
    assert list((tmp_path / "bulk").iterdir()) == []


def test_the_conditional_request_goes_through_the_shared_limiter(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    waits: list[float] = []
    monkeypatch.setattr(edgar_raw._LIMITER, "wait", waits.append)
    edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path, requests_per_second=9),
        client=_mock_client(lambda request: httpx.Response(304)),
    )
    assert waits == [pytest.approx(1 / 9)]


def test_a_304_hands_the_caller_the_same_bytes_and_no_zip_date(tmp_path: Path) -> None:
    """No look-ahead is unchanged (#2594): the bulk functions return only the
    cached path, never the response's `Last-Modified`, so the zip's date cannot
    reach a stamp (stamps come from each filing's `acceptanceDateTime`); and a
    304 hands back byte-identical bytes to the 200 before it, so whatever the
    caller parses, and every stamp it reads, is the same as today's."""
    fresh = _valid_zip_bytes("CIK0000000001.json", b'{"acceptanceDateTime": "x"}')
    responses = iter(
        [
            httpx.Response(200, content=fresh, headers={"Last-Modified": _LAST_MODIFIED}),
            httpx.Response(304, headers={"Last-Modified": "Fri, 01 Jan 2100 00:00:00 GMT"}),
        ]
    )
    settings = _settings(cache_dir=tmp_path)
    first = edgar_raw.bulk_submissions(
        settings=settings, client=_mock_client(lambda request: next(responses))
    )
    first_bytes = first.read_bytes()
    second = edgar_raw.bulk_submissions(
        settings=settings, client=_mock_client(lambda request: next(responses))
    )
    assert isinstance(second, Path) and second == first
    assert second.read_bytes() == first_bytes == fresh


@pytest.mark.parametrize(
    "bad", [pytest.param('"a"\r\nX-Injected: 1', id="crlf"), pytest.param('"café"', id="non-ascii")]
)
def test_a_sidecar_validator_that_is_not_printable_ascii_sends_an_unconditional_get(
    tmp_path: Path, bad: str
) -> None:
    _seed_cached_bulk(
        tmp_path, "companyfacts.zip", sidecar={"etag": bad, "last_modified": _LAST_MODIFIED}
    )
    seen: list[httpx.Request] = []
    fresh = _valid_zip_bytes("new.json")

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, content=fresh)

    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path), client=_mock_client(handler)
    )
    [request] = seen
    assert "If-None-Match" not in request.headers and "If-Modified-Since" not in request.headers
    assert "X-Injected" not in request.headers and path.read_bytes() == fresh


@pytest.mark.parametrize(
    "bad", [pytest.param('"a"\nX-Injected: 1', id="lf"), pytest.param('"café"', id="non-ascii")]
)
def test_a_response_validator_that_is_not_printable_ascii_writes_no_sidecar(
    tmp_path: Path, bad: str
) -> None:
    cached, _old = _seed_cached_bulk(tmp_path, "submissions.zip", sidecar={"etag": _ETAG})
    fresh = _valid_zip_bytes("new.json")
    headers = httpx.Headers({"Last-Modified": _LAST_MODIFIED})
    # httpx refuses CR/LF and non-ASCII when building headers, so set the raw value.
    headers._list.append((b"ETag", b"etag", bad.encode("utf-8")))
    path = edgar_raw.bulk_submissions(
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(lambda request: httpx.Response(200, content=fresh, headers=headers)),
    )
    assert path.read_bytes() == fresh
    assert not edgar_raw._validators_path(cached).exists()


def test_an_oversized_sidecar_is_refused_before_parsing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cached, _old = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar=None)
    edgar_raw._validators_path(cached).write_text(
        json.dumps(
            {
                "size": cached.stat().st_size,
                "mtime_ns": cached.stat().st_mtime_ns,
                "etag": _ETAG,
                "pad": "x" * 5000,
            }
        )
    )
    monkeypatch.setattr(
        edgar_raw.json, "loads", lambda _text: pytest.fail("an oversized sidecar was parsed")
    )
    assert edgar_raw._conditional_headers(cached) == {}


def test_a_deeply_nested_sidecar_sends_an_unconditional_get(tmp_path: Path) -> None:
    cached, _old = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar=None)
    edgar_raw._validators_path(cached).write_text("[" * 2000 + "]" * 2000)
    assert edgar_raw._conditional_headers(cached) == {}


def test_a_failed_sidecar_write_does_not_fail_a_good_download(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cached, _old = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    fresh = _valid_zip_bytes("new.json")

    def no_space(path: Path, data: bytes) -> None:
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(edgar_raw, "write_atomic", no_space)
    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path),
        client=_mock_client(
            lambda request: httpx.Response(200, content=fresh, headers={"ETag": '"n2"'})
        ),
    )
    assert path == cached and cached.read_bytes() == fresh
    assert not edgar_raw._validators_path(cached).exists()


def test_a_503_then_304_keeps_the_cached_zip(tmp_path: Path) -> None:
    cached, body = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    statuses = iter([503, 304])
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(next(statuses))

    path = edgar_raw.bulk_company_facts(
        settings=_settings(cache_dir=tmp_path, retry_backoff_seconds=0.001),
        client=_mock_client(handler),
    )
    assert len(seen) == 2 and all(r.headers["If-None-Match"] == _ETAG for r in seen)
    assert path == cached and cached.read_bytes() == body


def test_a_304_clears_the_rate_limit_block(tmp_path: Path) -> None:
    _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    edgar_raw._RATE_LIMIT_BLOCK.set()
    try:
        edgar_raw.bulk_company_facts(
            settings=_settings(cache_dir=tmp_path),
            client=_mock_client(lambda request: httpx.Response(304)),
        )
        assert not edgar_raw._RATE_LIMIT_BLOCK.is_set()
    finally:
        edgar_raw._RATE_LIMIT_BLOCK.clear()


def test_the_conditional_request_declares_the_user_agent(tmp_path: Path) -> None:
    _seed_cached_bulk(tmp_path, "submissions.zip", sidecar={"etag": _ETAG})
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(304)

    edgar_raw.bulk_submissions(settings=_settings(cache_dir=tmp_path), client=_mock_client(handler))
    [request] = seen
    assert request.headers["User-Agent"] == "TradePartner test-agent"
    assert request.headers["If-None-Match"] == _ETAG


def test_a_sidecar_for_a_same_size_zip_with_another_mtime_sends_an_unconditional_get(
    tmp_path: Path,
) -> None:
    """A zip swapped in by hand at the same size is not the one the sidecar was
    written for: its `st_mtime_ns` differs, so no validator is sent."""
    cached, body = _seed_cached_bulk(tmp_path, "companyfacts.zip", sidecar={"etag": _ETAG})
    stat = cached.stat()
    os.utime(cached, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert cached.stat().st_size == len(body)
    assert edgar_raw._conditional_headers(cached) == {}


# --- filing index and capped document read (T184b, #1597) -------------------

_ACC = "0000320193-17-000070"


def test_filing_index_returns_the_listed_names_in_order() -> None:
    body = {"directory": {"item": [{"name": "a.htm"}, {"name": "aapl-20170930.xml"}]}}
    client = _mock_client(lambda request: httpx.Response(200, json=body))
    assert edgar_raw.filing_index("320193", _ACC, settings=_settings(), client=client) == [
        "a.htm",
        "aapl-20170930.xml",
    ]


@pytest.mark.parametrize(
    "content",
    [
        b"<html>not json</html>",
        b"{}",
        b'{"directory": {}}',
        b'{"directory": {"item": "a.htm"}}',
        b'{"directory": {"item": [{"name": 3}]}}',
        b'{"directory": {"item": [{"size": "1"}]}}',
        b'{"directory": {"item": ["a.htm"]}}',
        b"[]",
    ],
)
def test_a_malformed_filing_index_raises_value_error(content: bytes) -> None:
    client = _mock_client(lambda request: httpx.Response(200, content=content))
    with pytest.raises(ValueError, match=r"index|JSON|Expecting"):
        edgar_raw.filing_index("320193", _ACC, settings=_settings(), client=client)


def test_filing_index_rejects_an_unsafe_accession_before_any_request() -> None:
    calls: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(str(request.url))
        return httpx.Response(200, json={})

    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.filing_index(
            "320193", "../etc/passwd", settings=_settings(), client=_mock_client(handler)
        )
    assert calls == []


class _CountingStream(httpx.SyncByteStream):
    """A response body of `total` chunks that records how many were pulled."""

    def __init__(self, chunk: bytes, total: int) -> None:
        self._chunk = chunk
        self._total = total
        self.pulled = 0

    def __iter__(self) -> Iterator[bytes]:
        for _ in range(self._total):
            self.pulled += 1
            yield self._chunk


def test_the_document_download_stops_at_the_cap_and_never_reads_past_it() -> None:
    stream = _CountingStream(b"x" * 1000, total=2_000)  # a 2 MB document
    client = _mock_client(lambda request: httpx.Response(200, stream=stream))
    head = edgar_raw.filing_document_head(
        "320193", _ACC, "a10-k.htm", max_bytes=4500, settings=_settings(), client=client
    )
    assert head == b"x" * 4500
    assert stream.pulled == 5  # the chunk that reached the cap, and none after it


def test_the_document_download_stops_when_the_caller_is_done() -> None:
    stream = _CountingStream(b"y" * 40_000, total=2_000)
    client = _mock_client(lambda request: httpx.Response(200, stream=stream))
    seen: list[int] = []

    def done(buffer: bytes) -> bool:
        seen.append(len(buffer))
        return True

    head = edgar_raw.filing_document_head(
        "320193",
        _ACC,
        "a10-k.htm",
        max_bytes=50_000_000,
        stop_when=done,
        settings=_settings(),
        client=client,
    )
    # Asked once the buffer had grown 64 KiB (two 40 KB chunks), then no more.
    assert seen == [80_000]
    assert len(head) == 80_000
    assert stream.pulled == 2


def test_a_document_shorter_than_the_cap_is_read_whole() -> None:
    client = _mock_client(lambda request: httpx.Response(200, content=b"short"))
    head = edgar_raw.filing_document_head(
        "320193", _ACC, "a10-k.htm", max_bytes=1000, settings=_settings(), client=client
    )
    assert head == b"short"


def test_the_document_download_retries_a_503_and_raises_on_a_404(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(edgar_raw.time, "sleep", lambda seconds: None)
    statuses = iter([503, 200])
    client = _mock_client(lambda request: httpx.Response(next(statuses), content=b"body"))
    head = edgar_raw.filing_document_head(
        "320193", _ACC, "a10-k.htm", max_bytes=100, settings=_settings(), client=client
    )
    assert head == b"body"
    with pytest.raises(httpx.HTTPStatusError):
        edgar_raw.filing_document_head(
            "320193",
            _ACC,
            "a10-k.htm",
            max_bytes=100,
            settings=_settings(),
            client=_mock_client(lambda request: httpx.Response(404)),
        )


def test_the_document_download_rejects_an_unsafe_filename_and_a_zero_cap() -> None:
    client = _mock_client(lambda request: httpx.Response(200, content=b"x"))
    with pytest.raises(edgar_raw.InvalidFilingReferenceError):
        edgar_raw.filing_document_head(
            "320193", _ACC, "../x.htm", max_bytes=10, settings=_settings(), client=client
        )
    with pytest.raises(ValueError, match="max_bytes"):
        edgar_raw.filing_document_head(
            "320193", _ACC, "a.htm", max_bytes=0, settings=_settings(), client=client
        )


# --- insider data sets moved host path (#2728) -----------------------------------

_LEGACY_INSIDER = "/files/structureddata/data/insider-transactions-data-sets/"
_CURRENT_INSIDER = "/files/datastandardsinnovation/data/insider-transactions-data-sets/"


def _insider_handler(served_at: str | None) -> tuple[_Handler, list[str]]:
    """Serve `<quarter>_form345.zip` only under `served_at` (None: nowhere); record paths."""
    asked: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        asked.append(request.url.path)
        if served_at is not None and request.url.path.startswith(served_at):
            return httpx.Response(200, headers={"ETag": "e1"}, content=_valid_zip_bytes())
        return httpx.Response(404)

    return handler, asked


def test_insider_bulk_reads_a_quarter_published_only_under_the_new_path(tmp_path: Path) -> None:
    """SEC lists 2026q2 onward under `datastandardsinnovation`, older quarters under
    `structureddata`; a 404 on the first is not "unpublished" until both 404 (#2728)."""
    settings = _settings(cache_dir=tmp_path)
    handler, asked = _insider_handler(_CURRENT_INSIDER)
    client = _mock_client(handler)
    both = [f"{prefix}2026q2_form345.zip" for prefix in (_LEGACY_INSIDER, _CURRENT_INSIDER)]
    fetched = edgar_raw.insider_bulk_zip("2026q2", settings=settings, client=client)
    assert fetched is not None and fetched[0].read_bytes() == _valid_zip_bytes()
    assert asked == both
    asked.clear()
    headers = edgar_raw.insider_bulk_validators("2026q2", settings=settings, client=client)
    assert headers is not None and headers["etag"] == "e1"
    assert asked == both


def test_insider_bulk_legacy_quarter_costs_one_request(tmp_path: Path) -> None:
    settings = _settings(cache_dir=tmp_path)
    handler, asked = _insider_handler(_LEGACY_INSIDER)
    client = _mock_client(handler)
    assert edgar_raw.insider_bulk_zip("2025q4", settings=settings, client=client) is not None
    assert edgar_raw.insider_bulk_validators("2025q4", settings=settings, client=client)
    assert asked == [f"{_LEGACY_INSIDER}2025q4_form345.zip"] * 2


def test_insider_bulk_is_unpublished_only_when_every_path_404s(tmp_path: Path) -> None:
    settings = _settings(cache_dir=tmp_path)
    handler, asked = _insider_handler(None)
    client = _mock_client(handler)
    assert edgar_raw.insider_bulk_zip("2026q4", settings=settings, client=client) is None
    assert edgar_raw.insider_bulk_validators("2026q4", settings=settings, client=client) is None
    assert len(asked) == 4
    assert not (tmp_path / "insider" / "2026q4_form345.zip").exists()
