"""#3822 (#3820 box 1): one bad EDGAR item never fails the whole run.

One classifier (`_item_failure`) and one recorder (`_isolated`): a document's
failure is counted in `_pending_failures`, a CIK's in `item_failed_ciks`
(which `ingest._fence_set` fences). Many failures still trip the share stop,
a streak still fails fast, and a 403/429 block, a path-safety trip or a
local OSError still propagates.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import httpx
import pytest
from edgar_transport import EdgarRouter, edgar_settings
from test_edgar_failures import _bare_source, _raise_status
from test_edgar_source_cik import (
    APPLE,
    COMPANY_FACTS_URL,
    _facts_router,
    _seed_apple,
    _settings,
    _shares,
    _source,
)
from test_edgar_stamp_check import CIK, CLOCK, FILINGS, SHIFTED, _header_url, _stamp
from test_edgar_stamp_check import _router as _stamp_router

from tradepartner.adapters import edgar as edgar_parsers
from tradepartner.adapters import edgar_source as es
from tradepartner.adapters.edgar_raw import InvalidFilingReferenceError
from tradepartner.adapters.edgar_source import FilingFailuresError
from tradepartner.adapters.edgar_validation import InputValidationError, ValidationFailures
from tradepartner.ingest import _fence_set, _unjudged_ciks


def _status(code: int) -> httpx.HTTPStatusError:
    request = httpx.Request("GET", "https://www.sec.gov/x")
    return httpx.HTTPStatusError(
        "boom", request=request, response=httpx.Response(code, request=request)
    )


@pytest.fixture(autouse=True)
def _no_sleep(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("tradepartner.adapters.edgar_raw.time.sleep", lambda _s: None)


# --- the classifier ---------------------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        ValueError("malformed"),
        _status(404),
        _status(410),
        _status(500),
        _status(502),
        _status(503),
        httpx.ReadTimeout("slow"),
        httpx.ConnectError("down"),
    ],
)
def test_an_items_own_failure_is_classified(error: BaseException) -> None:
    assert es._item_failure(error) is not None


@pytest.mark.parametrize(
    "error",
    [
        _status(403),
        _status(429),
        _status(400),
        InvalidFilingReferenceError("unsafe filename"),
        PermissionError("disk"),
        OSError("disk full"),
    ],
)
def test_a_block_a_path_trip_or_a_local_error_is_not_an_items_failure(
    error: BaseException,
) -> None:
    assert es._item_failure(error) is None


# --- one timeout on one document -------------------------------------------


def test_a_timeout_on_one_document_is_counted_and_the_run_continues(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)

    def timeout() -> None:
        raise httpx.ReadTimeout("slow")

    assert source._guarded("0000320193-26-000100", "10-K", timeout) is None
    assert source._guarded("0000320193-26-000101", "10-K", lambda: "ok") == "ok"
    assert source.failed_filings == 1
    assert source._pending_failures["0000320193-26-000100"][0] == "ReadTimeout"


def test_a_403_block_on_a_document_still_raises(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    for code in (403, 429):
        with pytest.raises(httpx.HTTPStatusError):
            source._guarded("0000320193-26-000100", "10-K", _raise_status(code))


# --- the recorder, kind="cik" ----------------------------------------------


def test_a_cik_failure_is_fenced_and_the_next_item_runs(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)

    def down() -> None:
        raise _status(502)

    assert source._isolated("0000000001", down, kind="cik", base_form="") is None
    assert source._isolated("0000000002", lambda: 7, kind="cik", base_form="") == 7
    assert set(source.item_failed_ciks) == {"0000000001"}
    # it is reported as a filing reason, so the run fences instead of failing
    assert source.filing_reasons()
    assert not source.outage_reasons()


def test_a_cik_block_or_path_trip_still_raises(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    for error in (_status(403), _status(429), InvalidFilingReferenceError("x"), OSError("full")):

        def boom(error: BaseException = error) -> None:
            raise error

        with pytest.raises(type(error)):
            source._isolated("0000000001", boom, kind="cik", base_form="")
    assert not source.item_failed_ciks


def test_many_cik_failures_still_trip_the_share_stop(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    for n in range(10):
        key = f"{n:010d}"
        if n % 2:
            source._isolated(key, lambda: 1, kind="cik", base_form="")
        else:
            source._isolated(key, _raise_status(503), kind="cik", base_form="")
    reasons = source.outage_reasons()
    assert any("isolated" in r for r in reasons)
    with pytest.raises(FilingFailuresError, match="isolated"):
        source.check_failures()


def test_a_few_cik_failures_among_many_do_not_trip_the_share(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    for n in range(100):
        key = f"{n:010d}"
        fn = _raise_status(503) if n in (10, 50) else (lambda: 1)
        source._isolated(key, fn, kind="cik", base_form="")
    assert len(source.item_failed_ciks) == 2
    assert not source.outage_reasons()


def test_an_outage_streak_fails_fast(tmp_path: Path) -> None:
    settings = _settings(tmp_path, filename_fetch_outage_ciks=3)
    source = _bare_source(tmp_path)
    source._settings = settings
    source._isolated("0000000001", _raise_status(502), kind="cik", base_form="")
    source._isolated("0000000002", _raise_status(502), kind="cik", base_form="")
    with pytest.raises(es.ItemOutageError, match="3 items in a row"):
        source._isolated("0000000003", _raise_status(502), kind="cik", base_form="")


def test_an_answered_item_resets_the_streak(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    source._settings = _settings(tmp_path, filename_fetch_outage_ciks=3)
    for n in range(12):
        fn = (lambda: 1) if n % 3 == 2 else _raise_status(502)
        source._isolated(f"{n:010d}", fn, kind="cik", base_form="")  # never 3 in a row


# --- one 5xx on one SGML header ---------------------------------------------


def test_a_5xx_on_one_sgml_header_leaves_the_stamp_out_and_the_run_continues(
    tmp_path: Path,
) -> None:
    settings = edgar_settings(tmp_path / "cache", stamp_sgml_check=True, retry_max_attempts=2)
    newest = FILINGS[0][0]
    router = _stamp_router(SHIFTED, {newest: 503})
    source, stamps = _stamp(settings, router)
    assert newest not in stamps  # left out: not cached, not unstampable
    assert CIK in source.item_failed_ciks
    # the next anchor decided, and the other stamps are the true acceptance
    assert {a: stamps[a].accepted_at for a, _, _ in FILINGS[1:]} == {
        a: at for a, _, at in FILINGS[1:]
    }


def test_a_403_on_a_header_still_stops_the_run(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path / "cache", stamp_sgml_check=True, retry_max_attempts=1)
    router = _stamp_router(SHIFTED, {FILINGS[0][0]: 403})
    with pytest.raises(httpx.HTTPStatusError):
        _stamp(settings, router)


def test_all_headers_down_does_not_count_toward_the_api_fallback(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path / "cache", stamp_sgml_check=True, retry_max_attempts=1)
    router = _stamp_router(SHIFTED, {a: 503 for a, _, _ in FILINGS})
    source, stamps = _stamp(settings, router)
    assert stamps == {}
    assert source._unread_runs() == {}  # an outage is not an "unreadable" run (#1686)
    assert _header_url(FILINGS[0][0]) in router.urls


# --- one bad submissions / companyfacts item ---------------------------------


def test_a_5xx_on_one_ciks_submissions_fences_it_and_continues(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path / "cache", retry_max_attempts=1)
    router = EdgarRouter()
    router.add(f"https://data.sec.gov/submissions/CIK{CIK}.json", 502)
    source = es.EdgarFilingSource(settings, client=router.client(), clock=lambda: CLOCK)
    memo = source._fetch_submissions(CIK, {"0001628280-26-065525"})
    assert memo.empty and not memo.records
    assert CIK in source.item_failed_ciks


def test_a_5xx_on_one_ciks_companyfacts_fences_it_and_continues(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    settings = settings.model_copy(
        update={"edgar": settings.edgar.model_copy(update={"retry_max_attempts": 1})}
    )
    router = _facts_router(**{APPLE: 502})
    source = _source(settings, router)
    _seed_apple(source)
    _shares(source, APPLE)  # FSN's share only; no raise
    assert APPLE in source.item_failed_ciks
    assert COMPANY_FACTS_URL.format(cik=APPLE) in router.urls


def test_one_malformed_companyfacts_json_is_fenced_and_the_run_continues(
    tmp_path: Path,
) -> None:
    router = _facts_router(**{APPLE: b"{not json"})
    source = _source(_settings(tmp_path), router)
    _seed_apple(source)
    _shares(source, APPLE)
    assert APPLE in source.item_failed_ciks
    # the recorded failure does not fail the gate: one of one attempt, under min_failed_filings
    source.validation_failures.raise_if_any(source._settings, fenced=True)


# --- raise_if_any judges by the share ----------------------------------------


def _collector(tmp_path: Path) -> ValidationFailures:
    from datetime import UTC, datetime

    return ValidationFailures(
        tmp_path / "edgar" / "validation", lambda: datetime(2026, 1, 1, tzinfo=UTC)
    )


def _bad() -> Any:
    raise ValueError("malformed")


def test_a_cik_failure_under_the_share_is_tolerated_only_when_fenced(tmp_path: Path) -> None:
    failures = _collector(tmp_path)
    for n in range(50):
        failures.collect("companyfacts.zip member", f"CIK{n:010d}.json", lambda: 1)
    failures.collect("companyfacts.zip member", f"CIK{99:010d}.json", _bad)
    settings = _settings(tmp_path)
    failures.raise_if_any(settings, fenced=True)  # one of 51: tolerated, listed on disk
    assert failures.ciks == {f"{99:010d}"}
    with pytest.raises(InputValidationError):
        failures.raise_if_any(settings)  # no fence at the call: zero tolerance, as before


def test_many_failures_over_the_share_still_raise(tmp_path: Path) -> None:
    failures = _collector(tmp_path)
    for n in range(10):
        failures.collect("companyfacts.zip member", f"CIK{n:010d}.json", lambda: 1)
    for n in range(10, 16):
        failures.collect("companyfacts.zip member", f"CIK{n:010d}.json", _bad)
    with pytest.raises(InputValidationError, match="6 input"):
        failures.raise_if_any(_settings(tmp_path), fenced=True)


def test_a_failure_naming_no_cik_or_a_stopped_pass_is_never_tolerated(tmp_path: Path) -> None:
    settings = _settings(tmp_path)
    one = _collector(tmp_path)
    for n in range(50):
        one.collect("form.idx", f"2020-QTR{n}", lambda: 1)
    one.collect("form.idx", "2020-QTR1", _bad)  # a whole quarter stays fatal
    with pytest.raises(InputValidationError):
        one.raise_if_any(settings, fenced=True)
    two = _collector(tmp_path)
    for n in range(50):
        two.collect("companyfacts API", f"CIK{n:010d}.json", lambda: 1)
    two.collect("companyfacts API", f"CIK{99:010d}.json", _bad)
    with pytest.raises(InputValidationError):
        two.raise_if_any(settings, fenced=True, stopped_by=RuntimeError("later"))


# --- the fence reads the new map ---------------------------------------------


def test_the_fence_set_and_the_unjudged_set_include_isolated_ciks(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)
    source._isolated("0000000007", _raise_status(502), kind="cik", base_form="")

    class _Recorded:
        def __init__(self, inner: Any) -> None:
            self._inner = inner

        def filing_index(self, _since: object) -> list[Any]:
            return []

    # `_unwrap` reads `.source`/`._source` chains; give it the bare source
    import tradepartner.ingest as ingest

    ingest_unwrap = ingest._unwrap
    try:
        ingest._unwrap = lambda x: source  # type: ignore[assignment]
        fenced, _n, _unmapped = _fence_set(_Recorded(source))  # type: ignore[arg-type]
        assert "0000000007" in fenced
        assert "0000000007" in _unjudged_ciks(source).ciks  # type: ignore[arg-type]
    finally:
        ingest._unwrap = ingest_unwrap  # type: ignore[assignment]


# --- row 14: _fail_closed ----------------------------------------------------


@pytest.mark.parametrize("error", [OverflowError("big"), RecursionError("deep")])
def test_fail_closed_turns_overflow_and_recursion_into_valueerror(error: Exception) -> None:
    @edgar_parsers._fail_closed
    def parse() -> None:
        raise error

    with pytest.raises(ValueError, match="malformed payload"):
        parse()


def test_an_isolated_cik_is_asked_again_by_the_next_incremental_run(tmp_path: Path) -> None:
    """The T320 touch cursor names it (quant-auditor #3825)."""
    from tradepartner.ingest import _touch_after_build

    source = _bare_source(tmp_path)
    source._isolated("0000000007", _raise_status(502), kind="cik", base_form="")
    cursor = _touch_after_build(source._settings, source, {}, frozenset())
    assert "0000000007" in cursor["filename_incomplete"]


def test_a_json_null_submissions_answer_is_a_failure_and_fenced(tmp_path: Path) -> None:
    """Greptile P1 on #3825: `null` is not "no failure"."""
    settings = edgar_settings(tmp_path / "cache", retry_max_attempts=1)
    router = EdgarRouter()
    router.add(f"https://data.sec.gov/submissions/CIK{CIK}.json", b"null")
    source = es.EdgarFilingSource(settings, client=router.client(), clock=lambda: CLOCK)
    memo = source._fetch_submissions(CIK, {"0001628280-26-065525"})
    assert memo.empty
    assert CIK in source.item_failed_ciks


def test_a_json_null_companyfacts_answer_is_a_failure_and_fenced(tmp_path: Path) -> None:
    router = _facts_router(**{APPLE: b"null"})
    source = _source(_settings(tmp_path), router)
    _seed_apple(source)
    _shares(source, APPLE)
    assert APPLE in source.item_failed_ciks


def test_a_json_null_older_submissions_page_is_a_failure_and_fenced(tmp_path: Path) -> None:
    settings = edgar_settings(tmp_path / "cache", retry_max_attempts=1)
    router = EdgarRouter()
    main = {
        "cik": CIK,
        "filings": {"recent": {}, "files": [{"name": f"CIK{CIK}-submissions-001.json"}]},
    }
    router.add(f"https://data.sec.gov/submissions/CIK{CIK}.json", main)
    router.add(f"https://data.sec.gov/submissions/CIK{CIK}-submissions-001.json", b"null")
    source = es.EdgarFilingSource(settings, client=router.client(), clock=lambda: CLOCK)
    memo = source._fetch_submissions(CIK, {"0001628280-26-065525"})
    assert memo.empty
    assert CIK in source.item_failed_ciks


def test_an_unwritable_list_is_never_tolerated(tmp_path: Path) -> None:
    """Greptile P2 on #3825: tolerate only once the full list is on disk."""
    blocker = tmp_path / "edgar"
    blocker.write_text("a file where the directory should be")
    failures = ValidationFailures(
        blocker / "validation", lambda: es.datetime(2026, 1, 1, tzinfo=es.UTC)
    )
    for n in range(50):
        failures.collect("companyfacts API", f"CIK{n:010d}.json", lambda: 1)
    failures.collect("companyfacts API", f"CIK{99:010d}.json", _bad)
    with pytest.raises(InputValidationError, match="not written"):
        failures.raise_if_any(_settings(tmp_path), fenced=True)


def test_a_document_timeout_is_transient_for_the_5xx_outage_rule(tmp_path: Path) -> None:
    source = _bare_source(tmp_path)

    def timeout() -> None:
        raise httpx.ReadTimeout("slow")

    for n in range(6):
        source._guarded(f"0000320193-26-00{n:04d}", "10-K", timeout)
    assert any("SEC 5xx" in r for r in source.outage_reasons())
