"""Tests for tradepartner.adapters.alpaca_prices (T12): parsers over T3's
recorded Alpaca payloads (`tests/fixtures/alpaca/`).

Plan T12: raw closes; `known_at` per the timing rules in `adapters.prices`;
corporate actions on the first-seen proxy (Alpaca gives no announcement
time, #101); symbols resolved through the security master, never by bare
ticker.
"""

from __future__ import annotations

import copy
import dataclasses
import json
from collections.abc import Iterator, Mapping
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any, ClassVar

import pytest
import requests
from alpaca.common.exceptions import APIError
from exchange_calendars.errors import DateOutOfBounds

from tradepartner.adapters.alpaca_prices import (
    AlpacaPriceSource,
    ChainWindow,
    ListingResolver,
    RegistrantEvidence,
    TickerSpan,
    _default_fetch_mergers,
    _default_fetch_name_changes,
    alpaca_symbol,
    feed_source,
    is_same_day_typo,
    parse_bars,
    parse_corporate_actions,
    registrant_evidence,
    same_alpaca_symbol,
)
from tradepartner.adapters.prices import (
    ActionType,
    CorporateAction,
    Merger,
    UnknownSecurityIdError,
    action_first_seen_known_at,
    announcement_date_known_at,
    bar_known_at,
)
from tradepartner.calendar import is_session, next_session, session_close
from tradepartner.config import AlpacaConfig, Settings
from tradepartner.store.dividend_reviews import ReviewedGroup, ReviewsError, parse_reviews

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "alpaca"


def _json(name: str) -> Any:
    return json.loads((FIXTURES / name).read_text())


def _listing(
    security_id: str,
    ticker: str,
    valid_from: date,
    class_title: str | None = None,
    provenance: str | None = None,
    known_at: datetime | None = None,
) -> dict[str, object]:
    row: dict[str, object] = {
        "security_id": security_id,
        "ticker": ticker,
        "valid_from": valid_from,
        "class_title": class_title,
    }
    if known_at is not None:  # #3291: the filing's own stamp orders a same-day pair
        row["known_at"] = known_at
    if provenance is not None:  # #1597: a listing read from a filing's own names
        row["provenance"] = provenance
    return row


def _filing_name(
    security_id: str, ticker: str, valid_from: date, class_title: str | None = None
) -> dict[str, object]:
    """A `listings` row read from a filing's own file names (#1597: a 10-K's
    XBRL instance prefix, a Nasdaq Form 25's exhibit ticker)."""
    return _listing(security_id, ticker, valid_from, class_title, "filing_name")


START = date(2016, 1, 4)
LISTINGS = [
    _listing("SEC_AAPL", "AAPL", START),
    _listing("SEC_MSFT", "MSFT", START),
    _listing("SEC_KO", "KO", START),
    _listing("BENCH:SPY", "SPY", START),
    _listing("BENCH:MTUM", "MTUM", START),
]


@pytest.fixture
def resolver() -> ListingResolver:
    return ListingResolver(LISTINGS)


class TestResolver:
    def test_ticker_change_keeps_one_security(self) -> None:
        resolver = ListingResolver(
            [
                _listing("SEC_META", "FB", date(2016, 1, 4)),
                _listing("SEC_META", "META", date(2022, 6, 9)),
            ]
        )
        assert resolver.resolve("FB", date(2020, 1, 2)) == "SEC_META"
        assert resolver.resolve("FB", date(2022, 6, 9)) is None
        assert resolver.resolve("META", date(2022, 6, 9)) == "SEC_META"
        assert resolver.resolve("META", date(2020, 1, 2)) is None

    def test_reused_ticker_goes_to_the_company_of_the_day(self) -> None:
        resolver = ListingResolver(
            [
                _listing("SEC_OLD", "REUSE", date(2016, 1, 4)),
                _listing("SEC_NEW", "REUSE", date(2022, 3, 1)),
            ]
        )
        assert resolver.resolve("REUSE", date(2021, 12, 31)) == "SEC_OLD"
        assert resolver.resolve("REUSE", date(2022, 3, 1)) == "SEC_NEW"

    def test_before_the_first_listing_is_unresolved(self, resolver: ListingResolver) -> None:
        assert resolver.resolve("AAPL", date(2015, 12, 31)) is None
        assert resolver.resolve("NOPE", date(2020, 1, 2)) is None

    def test_two_equities_starting_on_one_day_are_unassigned_not_raised(self) -> None:
        # Owner rule 3 (#735): Revlon and its parent both listed REV from
        # 2020-03-12; neither gets the rows, the run does not abort.
        resolver = ListingResolver(
            [
                _listing("0000887921", "REV", date(2020, 3, 12), "Class A Common Stock"),
                _listing("0000890547", "REV", date(2020, 3, 12), "Class A Common Stock"),
            ]
        )
        assert resolver.resolve("REV", date(2020, 6, 1)) is None
        assert resolver.report.ambiguous_spans == 2
        assert "2 ambiguous" in resolver.report.summary()

    def test_second_exchange_listing_same_ticker_is_one_span(self) -> None:
        resolver = ListingResolver(
            [_listing("SEC_X", "XX", START), _listing("SEC_X", "XX", date(2019, 5, 1))]
        )
        assert resolver.resolve("XX", date(2020, 1, 2)) == "SEC_X"
        assert resolver.symbols("SEC_X", START, date(2020, 1, 2)) == ["XX"]

    def test_a_same_day_typo_keeps_the_ticker_the_security_held(self) -> None:
        # #819 (was owner rule 2, #735): FutureFuel's cover page of
        # 2024-05-10 lists Ford's F beside its own FF. FutureFuel held FF
        # the day before, so F is a typo: FutureFuel keeps FF from that day
        # on (it lost about 600 sessions before), and Ford keeps F.
        day = date(2024, 5, 10)
        resolver = ListingResolver(
            [
                _listing("0000037996", "F", date(1994, 2, 10)),
                _listing("0000037996", "F", date(2019, 7, 24), "Common Stock"),
                _listing("0001337298", "FF", date(2005, 9, 2)),
                _listing("0001337298", "FF", date(2020, 8, 7), "Common Stock"),
                _listing("0001337298", "F", day, "Common Stock"),
                _listing("0001337298", "FF", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("FF", date(2024, 5, 9)) == "0001337298"
        assert resolver.resolve("FF", day) == "0001337298"
        assert resolver.resolve("FF", date(2026, 9, 30)) == "0001337298"
        assert resolver.resolve("F", day) == "0000037996"
        assert resolver.resolve("F", date(2026, 9, 30)) == "0000037996"
        assert resolver.symbols("0001337298", day, date(2026, 9, 30)) == ["FF"]
        assert resolver.report.same_day_typos == 1
        assert (resolver.report.same_day_securities, resolver.report.same_day_listings) == (0, 0)
        assert "1 same-day typo listings dropped" in resolver.report.summary()

    def test_a_same_day_typo_after_a_second_exchange_keeps_the_ticker(self) -> None:
        # TMPM (2022-03-17) names its warrants' TMPMW on the common's row;
        # CLRC (2024-03-14) names CLCR, its ticker of 2022, again.
        tmpm, clrc = "0001823524", "0001903392"
        resolver = ListingResolver(
            [
                _listing(tmpm, "TMPM", date(2020, 11, 30), "Class A Ordinary Shares"),
                _listing(tmpm, "TMPM", date(2022, 3, 17), "Class A Ordinary Shares"),
                _listing(tmpm, "TMPMW", date(2022, 3, 17), "Class A Ordinary Shares"),
                _listing(clrc, "CLCR", date(2022, 6, 10), "Class A Ordinary Share"),
                _listing(clrc, "CLRC", date(2022, 11, 9), "Class A Ordinary Share"),
                _listing(clrc, "CLCR", date(2024, 3, 14), "Class A Ordinary Share"),
                _listing(clrc, "CLRC", date(2024, 3, 14), "Class A Ordinary Share"),
            ]
        )
        assert resolver.resolve("TMPM", date(2022, 3, 17)) == tmpm
        assert resolver.resolve("TMPM", date(2023, 1, 3)) == tmpm
        assert resolver.resolve("TMPMW", date(2022, 3, 17)) is None
        assert resolver.resolve("CLRC", date(2024, 3, 14)) == clrc
        assert resolver.resolve("CLCR", date(2024, 3, 14)) is None
        assert resolver.resolve("CLCR", date(2022, 7, 1)) == clrc
        assert resolver.report.same_day_typos == 2

    def test_two_new_tickers_on_one_day_are_unassigned_from_that_day(self) -> None:
        # Owner rule 2 (#735) where neither ticker is the one held before:
        # nothing shows which is right, so neither is assigned.
        day = date(2024, 5, 10)
        resolver = ListingResolver(
            [
                _listing("0000037996", "F", date(1994, 2, 10)),
                _listing("0001337298", "FF", date(2020, 8, 7), "Common Stock"),
                _listing("0001337298", "F", day, "Common Stock"),
                _listing("0001337298", "FFX", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("FF", date(2024, 5, 9)) == "0001337298"
        assert resolver.resolve("FFX", day) is None
        assert resolver.resolve("F", day) == "0000037996"
        assert resolver.symbols("0001337298", day, date(2024, 5, 31)) == []
        assert (resolver.report.same_day_securities, resolver.report.same_day_listings) == (1, 2)
        assert resolver.report.same_day_typos == 0

    def test_a_same_day_pair_is_decided_by_the_later_filing(self) -> None:
        # #3291 (Aeva, 0001789029): the SPAC's 06:33 filing of 2021-06-02
        # lists IPV, the 17:01 one lists AEVA. Nothing was held before, so
        # it is no typo; the later filing is the rename and wins the day.
        day = date(2021, 6, 2)
        aeva = "0001789029"
        resolver = ListingResolver(
            [
                _listing(aeva, "IPV", day, known_at=datetime(2021, 6, 2, 6, 33, tzinfo=UTC)),
                _listing(aeva, "AEVA", day, known_at=datetime(2021, 6, 2, 17, 1, tzinfo=UTC)),
                _listing(aeva, "AEVA", date(2025, 3, 20)),
            ]
        )
        assert resolver.resolve("AEVA", day) == aeva
        assert resolver.resolve("AEVA", date(2026, 11, 6)) == aeva
        assert resolver.resolve("IPV", day) is None
        assert (resolver.report.same_day_securities, resolver.report.same_day_listings) == (0, 0)

    def test_a_same_day_pair_whose_later_filing_is_unconfirmed_stays_unassigned(self) -> None:
        # #3291 (quant-auditor): the later filing may be a slip naming
        # another company's ticker; without a next row under it, no winner.
        day = date(2021, 6, 2)
        sid = "0001789029"
        early, late = (
            datetime(2021, 6, 2, 6, 33, tzinfo=UTC),
            datetime(2021, 6, 2, 17, 1, tzinfo=UTC),
        )
        for rest in ([], [_listing(sid, "IPV", date(2022, 1, 3))]):
            resolver = ListingResolver(
                [
                    _listing(sid, "IPV", day, known_at=early),
                    _listing(sid, "AEVA", day, known_at=late),
                    *rest,
                ]
            )
            assert resolver.resolve("AEVA", day) is None

    def test_a_same_day_pair_with_an_unstamped_row_stays_unassigned(self) -> None:
        day = date(2021, 6, 2)
        sid = "0001789029"
        resolver = ListingResolver(
            [
                _listing(sid, "IPV", day),
                _listing(sid, "AEVA", day, known_at=datetime(2021, 6, 2, 17, 1, tzinfo=UTC)),
                _listing(sid, "AEVA", date(2025, 3, 20)),
            ]
        )
        assert resolver.resolve("AEVA", date(2026, 11, 6)) is None

    def test_a_same_day_pair_filed_at_one_moment_stays_unassigned(self) -> None:
        # #3291: a tie on `known_at` (or no stamp) shows nothing; as before.
        day = date(2021, 6, 2)
        stamp = datetime(2021, 6, 2, 17, 1, tzinfo=UTC)
        resolver = ListingResolver(
            [
                _listing("0001789029", "IPV", day, known_at=stamp),
                _listing("0001789029", "AEVA", day, known_at=stamp),
            ]
        )
        assert resolver.resolve("AEVA", day) is None
        assert (resolver.report.same_day_securities, resolver.report.same_day_listings) == (1, 2)

    def test_notes_and_preferred_under_the_common_ticker_are_left_out(self) -> None:
        # Owner rule 1 (#735): JNJ's notes and KSU's preferred list under
        # the common's ticker; the common resolves, the others are counted.
        jnj, ksu = "0000200406", "0000054480"
        resolver = ListingResolver(
            [
                _listing(jnj, "JNJ", START),
                _listing(
                    f"{jnj}:0-650pct-notes-due-may-2024",
                    "JNJ",
                    date(2019, 7, 29),
                    "0.650% Notes due May 2024",
                ),
                _listing(
                    f"{jnj}:floating-rate-notes",
                    "JNJ",
                    date(2019, 7, 29),
                    "Floating Rate Notes due 2020",
                ),
                _listing(ksu, "KSU", date(2019, 7, 19), "Common Stock, $.01 Par Value"),
                _listing(
                    f"{ksu}:preferred-stock",
                    "KSU",
                    date(2019, 7, 19),
                    "Preferred Stock, Par Value $25 Per Share",
                ),
                _listing(
                    f"{ksu}:rights", "KSU", date(2019, 7, 19), "Preferred Stock Purchase Rights"
                ),
            ]
        )
        assert resolver.resolve("JNJ", date(2020, 1, 2)) == jnj
        assert resolver.resolve("KSU", date(2020, 1, 2)) == ksu
        assert resolver.report.non_equity == {"debt": 1, "coupon": 1, "preferred": 2}
        notes = f"{jnj}:0-650pct-notes-due-may-2024"
        assert resolver.knows(notes)
        assert resolver.symbols(notes, START, date(2020, 1, 2)) == []

    def test_a_note_starting_after_the_common_does_not_take_its_ticker(self) -> None:
        # The silent case: the latest span wins a ticker, so a note listed
        # under MSFT years after the common would otherwise price as MSFT.
        resolver = ListingResolver(
            [
                _listing("0000789019", "MSFT", START),
                _listing(
                    "0000789019:2-125pct-notes-due-2021",
                    "MSFT",
                    date(2019, 10, 23),
                    "2.125% Notes due 2021",
                ),
            ]
        )
        assert resolver.resolve("MSFT", date(2020, 1, 2)) == "0000789019"

    def test_a_later_class_of_the_company_never_takes_its_ticker(self) -> None:
        # AIN: the cover page of 2019 lists the unlisted Class B under the
        # Class A's ticker. The Class A keeps it; the Class B never holds
        # it, not even after the Class A moves to another ticker.
        resolver = ListingResolver(
            [
                _listing("0000819793", "AIN", START),
                _listing(
                    "0000819793:class-b-common-stock",
                    "AIN",
                    date(2019, 7, 31),
                    "Class B Common Stock",
                ),
                _listing("0000819793", "AINX", date(2023, 1, 3), "Class A Common Stock"),
            ]
        )
        assert resolver.resolve("AIN", date(2020, 1, 2)) == "0000819793"
        assert resolver.resolve("AIN", date(2023, 6, 1)) is None
        assert resolver.report.later_class_spans == 1

    def test_another_company_taking_the_ticker_later_still_wins(self) -> None:
        resolver = ListingResolver(
            [
                _listing("0000000001", "REUSE", START, "Common Stock"),
                _listing("0000000002", "REUSE", date(2022, 3, 1), "Common Stock"),
            ]
        )
        assert resolver.resolve("REUSE", date(2022, 3, 1)) == "0000000002"
        assert resolver.report.later_class_spans == 0

    @pytest.mark.parametrize(
        "ticker",
        ["", "N/A", "n/a", "NA", "None", "NONE", "Not applicable", "-", " 0 ", "true", "No"],
    )
    def test_placeholder_tickers_are_left_out(self, ticker: str) -> None:
        resolver = ListingResolver(
            [
                _listing("0000000001", ticker, START, "Common Stock"),
                _listing("0000000002", ticker, START, "Common Stock"),
                _listing("0000000003", "ABC", START, "Common Stock"),
                _listing("0000000003", ticker, START, "Common Stock"),  # no second ticker
            ]
        )
        assert resolver.resolve(ticker, date(2020, 1, 2)) is None
        assert resolver.resolve("ABC", date(2020, 1, 2)) == "0000000003"
        assert resolver.report.placeholder == 3
        assert resolver.report.same_day_securities == 0
        assert resolver.symbols("0000000001", START, date(2020, 1, 2)) == []

    def test_ticker_taken_through_a_rename_is_contested(self) -> None:
        # Roundhill's ETF traded as META before Facebook renamed FB -> META;
        # Alpaca serves Facebook's history under META too (#104).
        resolver = ListingResolver(
            [
                _listing("SEC_ROUNDHILL", "META", date(2021, 6, 30)),
                _listing("SEC_FB", "FB", START),
                _listing("SEC_FB", "META", date(2022, 6, 9)),
            ]
        )
        assert resolver.resolve("META", date(2021, 9, 1)) is None
        assert resolver.resolve("META", date(2022, 7, 1)) == "SEC_FB"
        assert resolver.resolve("FB", date(2021, 9, 1)) == "SEC_FB"
        [span] = resolver.contested_spans
        assert (span.security_id, span.ticker) == ("SEC_ROUNDHILL", "META")
        payload = {
            "feed": "sip",
            "bars": {
                "META": [
                    {
                        "t": "2021-09-01T04:00:00Z",
                        "o": 380,
                        "h": 385,
                        "l": 378,
                        "c": 382.0,
                        "v": 9_000_000,
                        "n": 90_000,
                        "vw": 381.0,
                    }
                ]
            },
        }
        parsed = parse_bars(payload, resolver.resolve)
        assert not parsed.bars
        assert parsed.unresolved == (("META", date(2021, 9, 1)),)

    def test_plain_reuse_is_not_contested(self) -> None:
        resolver = ListingResolver(
            [_listing("SEC_OLD", "REUSE", START), _listing("SEC_NEW", "REUSE", date(2022, 3, 1))]
        )
        assert resolver.contested_spans == ()

    @pytest.mark.parametrize("ticker", ["TRUE", "NO"])
    def test_a_word_ticker_in_capitals_resolves(self, ticker: str) -> None:
        resolver = ListingResolver([_listing("0000000001", ticker, START, "Common Stock")])
        assert resolver.resolve(ticker, date(2020, 1, 2)) == "0000000001"

    def test_a_later_not_applicable_row_never_takes_na(self) -> None:
        # #736 review: Nano Labs trades as NA; Courtside's cover page (2023,
        # exchange NONE) and BioCancell's untraded ordinary shares (2024)
        # also write NA. NA holds nothing: no row goes to the wrong company.
        resolver = ListingResolver(
            [
                _listing(
                    "0001872302",
                    "NA",
                    date(2022, 6, 10),
                    "American depositary shares, each representing two Class A shares",
                ),
                _listing("0001940177", "NA", date(2023, 8, 14), "NA"),
                _listing(
                    "0001534248:ordinary-shares",
                    "NA",
                    date(2024, 3, 28),
                    "Ordinary shares, no par-value",
                ),
            ]
        )
        for session in (date(2022, 7, 1), date(2023, 8, 15), date(2024, 3, 29), date(2026, 9, 30)):
            assert resolver.resolve("NA", session) is None
        assert resolver.report.placeholder == 3

    def test_a_left_out_listing_still_shadows_an_older_company(self) -> None:
        # Company 3's units take T in 2015: company 1's span (2005, never
        # ended by a later listing) must not get 2016's bars back.
        resolver = ListingResolver(
            [
                _listing("0000000001", "T", date(2005, 1, 3), "Common Stock"),
                _listing("0000000003:units", "T", date(2015, 1, 2), "Units"),
            ]
        )
        assert resolver.resolve("T", date(2014, 12, 31)) == "0000000001"
        assert resolver.resolve("T", date(2016, 1, 4)) is None

    def test_a_later_class_still_shadows_an_older_company(self) -> None:
        resolver = ListingResolver(
            [
                _listing("0000000001", "T", date(2005, 1, 3), "Common Stock"),
                _listing("0000000002", "T", date(2010, 1, 4), "Class A Common Stock"),
                _listing("0000000002:class-b", "T", date(2012, 1, 3), "Class B Common Stock"),
                _listing("0000000002", "U", date(2014, 1, 2), "Class A Common Stock"),
            ]
        )
        assert resolver.resolve("T", date(2011, 1, 3)) == "0000000002"
        assert resolver.resolve("T", date(2013, 1, 2)) == "0000000002"
        assert resolver.resolve("T", date(2015, 1, 2)) is None

    def test_a_warrant_row_on_the_commons_day_does_not_cost_the_common(self) -> None:
        resolver = ListingResolver(
            [
                _listing("0000000001", "ABC", START, "Class A Common Stock"),
                _listing("0000000001", "ABCW", START, "Redeemable Warrants"),
            ]
        )
        assert resolver.resolve("ABC", date(2020, 1, 2)) == "0000000001"
        assert resolver.report.same_day_securities == 0

    def test_listings_from_a_later_day_never_change_an_earlier_mapping(self) -> None:
        # No look-ahead: dropping every row from `cut` on leaves each
        # earlier session's mapping as it was (renames aside: contested
        # spans are the documented exception).
        cut = date(2019, 7, 1)
        rows = [
            _listing("0000000001", "AAA", START),
            _listing(
                "0000000001",
                "AAA",
                date(2020, 2, 3),
                "Common Shares (including Rights under Shareholder Rights Plan)",
            ),
            _listing("0000000001:notes", "AAA", date(2019, 10, 1), "1.5% Notes due 2029"),
            _listing("0000000002", "BBB", START),
            _listing("0000000002", "BB", date(2021, 3, 1), "Common Stock"),
            _listing("0000000002", "BBB", date(2021, 3, 1), "Common Stock"),
            _listing("0000000003", "CCC", START),
            _listing("0000000003:class-b", "CCC", date(2019, 8, 1), "Class B Common Stock"),
            _listing("0000000004", "DDD", START),
            _listing("0000000005:warrants", "DDD", date(2020, 6, 1), "Warrants"),
            _listing("0000000006", "EEE", date(2017, 5, 1), "Common Stock"),
            _listing("0000000007", "EEE", date(2019, 9, 3), "Common Stock"),
        ]
        full = ListingResolver(rows)
        early = ListingResolver([r for r in rows if r["valid_from"] < cut])  # type: ignore[operator]
        sessions = [date(y, m, 1) for y in range(2016, 2020) for m in range(1, 13)]
        for ticker in ("AAA", "BBB", "BB", "CCC", "DDD", "EEE"):
            for session in (s for s in sessions if s < cut):
                assert full.resolve(ticker, session) == early.resolve(ticker, session), (
                    ticker,
                    session,
                )
        assert full.resolve("AAA", date(2019, 3, 1)) == "0000000001"

    def test_symbols_over_a_range(self) -> None:
        resolver = ListingResolver(
            [
                _listing("SEC_META", "FB", date(2016, 1, 4)),
                _listing("SEC_META", "META", date(2022, 6, 9)),
            ]
        )
        assert resolver.symbols("SEC_META", date(2022, 1, 3), date(2022, 12, 30)) == ["FB", "META"]
        assert resolver.symbols("SEC_META", date(2023, 1, 3), date(2023, 12, 29)) == ["META"]
        assert resolver.symbols("SEC_NONE", date(2023, 1, 3), date(2023, 12, 29)) == []


def _shares(security_id: str, as_of: date, value: float, known: date) -> dict[str, object]:
    return {
        "security_id": security_id,
        "fact_name": "shares_outstanding",
        "as_of_date": as_of,
        "value": value,
        "known_at": datetime(known.year, known.month, known.day, 16, tzinfo=UTC),
    }


def _ended(
    security_id: str,
    ticker: str,
    class_title: str,
    effective_on: date,
    status: str = "delisted",
    valid_from: date = date(1994, 1, 3),
    end_session: date | None = None,
    delisting_filed_at: datetime | None = None,
) -> dict[str, object]:
    """A `listing_ends_as_of` row: the listing (from `valid_from`) ended by a
    Form 25, its last bar before the security's next row `end_session`."""
    filed = {} if delisting_filed_at is None else {"delisting_filed_at": delisting_filed_at}
    return filed | {
        "security_id": security_id,
        "ticker": ticker,
        "class_title": class_title,
        "valid_from": valid_from,
        "status": status,
        "effective_on": effective_on,
        "end_session": end_session,
    }


RUN_DAY = date(2026, 10, 4)


def _evidence(
    facts: list[dict[str, object]],
    ends: list[dict[str, object]] | None = None,
    as_of: date = RUN_DAY,
    filed_bars: dict[tuple[str, date], date] | None = None,
    listed_symbols: tuple[str, ...] = (),
    asset_symbols: tuple[str, ...] = (),
) -> RegistrantEvidence:
    return registrant_evidence(
        facts,
        ends or [],
        as_of=as_of,
        quiet_after_days=180,
        transfer_window_sessions=5,
        filed_bars=filed_bars,
        listed_symbols=listed_symbols,
        asset_symbols=asset_symbols,
    )


# Real cases from backfill pre-flight F (#793), store values as filed.
AEP, AEP_TEXAS = "0000004904", "0001721781"
AEP_LISTINGS = [
    _listing(AEP, "AEP", date(1994, 5, 16)),
    _listing(AEP, "AEP", date(2025, 2, 13), "Common Stock, $6.50 par value"),
    _listing(AEP_TEXAS, "AEP", date(2026, 7, 30), "Common Stock, $6.50 par value"),
]
AEP_FACTS = [
    _shares(AEP, date(2026, 5, 5), 544104955, date(2026, 5, 5)),
    _shares(AEP, date(2026, 7, 30), 544397352, date(2026, 7, 30)),
    _shares(AEP_TEXAS, date(2026, 7, 30), 544397352, date(2026, 7, 30)),
]
MGEE, MGE = "0001161728", "0000061339"
MGEE_LISTINGS = [
    _listing(MGEE, "MGEE", date(2019, 8, 7), "Common Stock, $1 Par Value"),
    _listing(MGE, "MGEE", date(2026, 2, 27), "Common Stock, $1 Par Value"),
]
MGEE_FACTS = [
    _shares(MGE, date(2015, 7, 31), 34668370, date(2015, 8, 6)),
    _shares(MGEE, date(2025, 10, 30), 36541849, date(2025, 11, 5)),
    _shares(MGEE, date(2026, 2, 20), 36563899, date(2026, 2, 24)),
    _shares(MGE, date(2026, 2, 20), 17347894, date(2026, 2, 27)),
    _shares(MGEE, date(2026, 7, 31), 37784012, date(2026, 8, 5)),
]
#: #4102: a claim no share count settles. The claimant's only count is years
#: old, and the holder (filing late, so not quiet) has reported no count for
#: a date since the claim began, so the claim stays disputed.
UNPROVEN_FACTS = [
    _shares(MGE, date(2015, 7, 31), 34668370, date(2015, 8, 6)),
    _shares(MGEE, date(2026, 1, 30), 36563899, date(2026, 8, 5)),
]
# #4102, real cases from the 2026-12-05 store audit, store values as filed.
SPIRE, SPIRE_MO = "0001126956", "0000057183"  # Spire Inc., Laclede Gas (Spire Missouri)
SR_LISTINGS = [
    _listing(SPIRE, "SR", date(2001, 10, 1)),
    _listing(SPIRE, "SR", date(2019, 11, 26), "Common Stock $1.00 par value"),
    _listing(SPIRE_MO, "SR", date(2023, 4, 25), "Common Stock $1.00 par value"),
]
SR_FACTS = [
    _shares(SPIRE, date(2023, 1, 27), 52546143, date(2023, 2, 1)),
    _shares(SPIRE_MO, date(2023, 1, 27), 25325, date(2023, 4, 25)),
    _shares(SPIRE, date(2026, 7, 31), 59112807, date(2026, 8, 5)),
]
NAVIENT, NAVIENT_HOLDINGS = "0001593538", "0002152623"
NAVI_LISTINGS = [
    _listing(NAVIENT, "NAVI", date(2013, 12, 6)),
    _listing(NAVIENT, "NAVI", date(2019, 11, 1), "Common stock, par value $.01 per share"),
    _listing(NAVIENT_HOLDINGS, "NAVI", date(2026, 11, 2)),
    _listing(NAVIENT_HOLDINGS, "NAVI", date(2026, 11, 4), "Common stock, par value $.01 per share"),
]
NAVI_KNOWN = date(2026, 11, 4)
NAVI_FACTS = [
    _shares(NAVIENT, date(2026, 6, 30), 93783828, date(2026, 8, 7)),
    _shares(NAVIENT_HOLDINGS, date(2026, 9, 30), 92713474, NAVI_KNOWN),
]


class TestRegistrantCheck:
    """Rule 6 (#793): another company's later span of a ticker takes it only
    from a holder that has left it (a delisted equity listing) or gone
    quiet; until then it is a co-registrant or disputed claim."""

    def test_a_subsidiary_citing_the_parents_ticker_never_takes_it(self) -> None:
        # AEP Texas's cover page of 2026-07-30 lists AEP's common stock and
        # reports AEP's share count: a co-registrant, AEP keeps its bars.
        resolver = ListingResolver(AEP_LISTINGS, _evidence(AEP_FACTS))
        assert resolver.resolve("AEP", date(2026, 9, 15)) == AEP
        assert resolver.symbols(AEP_TEXAS, date(2026, 1, 2), date(2026, 9, 30)) == []
        assert resolver.report.co_registrant_spans == 1
        assert "1 co-registrant and 0 disputed claims" in resolver.report.summary()

    def test_an_operating_partnership_citing_the_reits_ticker_never_takes_it(self) -> None:
        maa, maa_lp = "0000912595", "0001581776"
        resolver = ListingResolver(
            [
                _listing(maa, "MAA", date(1996, 5, 14)),
                _listing(maa, "MAA", date(2019, 10, 31), "Common Stock, par value $.01"),
                _listing(maa_lp, "MAA", date(2025, 10, 31), "Common Stock, par value $.01"),
            ],
            _evidence(
                [
                    _shares(maa_lp, date(2013, 11, 4), 74776229, date(2013, 11, 7)),
                    _shares(maa, date(2025, 10, 27), 117081742, date(2025, 10, 31)),
                    _shares(maa_lp, date(2025, 10, 27), 117081742, date(2025, 10, 31)),
                    _shares(maa, date(2026, 7, 30), 116021957, date(2026, 7, 30)),
                ],
                # A preferred listing's delisting is not the common leaving.
                [_ended(maa, "MAA-PI", "8.50% Series I Preferred Stock", date(2026, 10, 1))],
            ),
        )
        assert resolver.resolve("MAA", date(2026, 9, 15)) == maa

    def test_a_co_registrant_never_inherits_the_parents_old_ticker(self) -> None:
        # MPT's operating partnership cites MPW; the REIT moves to MPT. The
        # partnership never traded MPW and does not take it then.
        listings = [*AEP_LISTINGS, _listing(AEP, "AEPX", date(2026, 9, 1), "Common Stock")]
        resolver = ListingResolver(listings, _evidence(AEP_FACTS))
        assert resolver.resolve("AEP", date(2026, 8, 31)) == AEP
        assert resolver.resolve("AEP", date(2026, 9, 15)) is None
        assert resolver.symbols(AEP_TEXAS, date(2026, 1, 2), date(2026, 12, 31)) == []

    def test_an_old_shared_count_is_no_proof_of_a_combined_filing(self) -> None:
        # Two counts that match years before the claim are a coincidence,
        # not the combined filing that produced the claimant's listing.
        facts = [
            _shares(MGE, date(2019, 3, 31), 5000000, date(2019, 4, 30)),
            _shares(MGEE, date(2019, 3, 31), 5000000, date(2019, 4, 30)),
            *UNPROVEN_FACTS,
        ]
        resolver = ListingResolver(MGEE_LISTINGS, _evidence(facts))
        assert resolver.resolve("MGEE", date(2026, 9, 15)) is None
        assert resolver.report.disputed_spans == 1

    def test_a_waiting_claim_never_ties_with_a_new_listing_on_its_first_day(self) -> None:
        holdings, spinco, newco = "0001808834", "0001821393", "0009999999"
        resolver = ListingResolver(
            [
                _listing(holdings, "AAN", date(2020, 10, 29), "Common Stock"),
                _listing(holdings, "PRG", date(2021, 2, 25), "Common Stock"),
                _listing(spinco, "AAN", date(2021, 2, 23), "Common Stock"),
                _listing(newco, "AAN", date(2021, 2, 25), "Common Stock"),
            ],
            _evidence([_shares(holdings, date(2026, 7, 24), 39000000, date(2026, 7, 29))]),
        )
        assert resolver.resolve("AAN", date(2021, 3, 1)) == newco
        assert resolver.report.ambiguous_spans == 0

    def test_an_exchange_transfer_is_not_the_holder_leaving(self) -> None:
        ends = [_ended(AEP, "AEP", "Common Stock", date(2019, 3, 1), status="transferred")]
        resolver = ListingResolver(AEP_LISTINGS, _evidence(AEP_FACTS, ends))
        assert resolver.resolve("AEP", date(2026, 9, 15)) == AEP

    def test_a_claim_on_a_live_holders_ticker_without_proof_is_disputed(self) -> None:
        # No share count since the claim began settles it: nothing shows which
        # registrant's stock trades, so the ticker resolves to nothing while
        # both last.
        resolver = ListingResolver(MGEE_LISTINGS, _evidence(UNPROVEN_FACTS))
        assert resolver.resolve("MGEE", date(2026, 2, 26)) == MGEE
        assert resolver.resolve("MGEE", date(2026, 9, 15)) is None
        assert resolver.symbols(MGE, date(2026, 1, 2), date(2026, 9, 30)) == []
        assert resolver.report.disputed_spans == 1
        assert "0 co-registrant and 1 disputed claims" in resolver.report.summary()

    def test_a_subsidiary_reporting_its_own_smaller_count_never_takes_the_ticker(self) -> None:
        # #4102: Madison Gas & Electric lists MGE Energy's MGEE from 2026-02-27
        # and reports its own share count (17.3M, all held by the parent); MGE
        # Energy reports its 37.8M since. The parent's is the listed stock.
        resolver = ListingResolver(MGEE_LISTINGS, _evidence(MGEE_FACTS))
        assert resolver.resolve("MGEE", date(2026, 2, 26)) == MGEE
        assert resolver.resolve("MGEE", date(2026, 9, 15)) == MGEE
        assert resolver.symbols(MGE, date(2026, 1, 2), date(2026, 9, 30)) == []
        assert resolver.report.disputed_spans == 0
        assert resolver.report.subsidiary_spans == 1
        assert "1 subsidiary and 0 successor claims settled by share counts" in (
            resolver.report.summary()
        )

    def test_a_subsidiary_filing_before_the_parents_next_count_never_takes_the_ticker(
        self,
    ) -> None:
        # quant-auditor on #4135: replayed on 2026-03-15, MG&E's count (known
        # 02-27) is newer than MGE Energy's (known 02-24); both are for
        # 2026-02-20, so the parent keeps MGEE, never the subsidiary for a while.
        known = [f for f in MGEE_FACTS if f["known_at"] <= datetime(2026, 3, 15, tzinfo=UTC)]
        resolver = ListingResolver(MGEE_LISTINGS, _evidence(known, as_of=date(2026, 3, 15)))
        assert resolver.resolve("MGEE", date(2026, 3, 13)) == MGEE
        assert resolver.symbols(MGE, date(2026, 2, 2), date(2026, 3, 13)) == []

    def test_a_subsidiary_whose_count_is_newer_than_the_parents_stays_disputed(self) -> None:
        # quant-auditor on #4135 (the blocker's shape): the parent's latest
        # count is for 2025-10-30, the subsidiary's for 2026-02-20 (no shared
        # date). Replayed before the parent's next count, MGEE is no one's,
        # never the subsidiary's.
        facts = [MGEE_FACTS[0], MGEE_FACTS[1], MGEE_FACTS[3]]
        for run_day in (date(2026, 3, 15), date(2026, 4, 30)):
            resolver = ListingResolver(MGEE_LISTINGS, _evidence(facts, as_of=run_day))
            assert resolver.resolve("MGEE", date(2026, 3, 13)) is None
            assert resolver.symbols(MGE, date(2026, 2, 2), date(2026, 3, 13)) == []

    def test_a_predecessor_filing_as_a_tiny_subsidiary_never_keeps_the_ticker(self) -> None:
        # quant-auditor on #4135: OLD (50.0M) is replaced by holdco NEW on
        # XYZ from 2026-03-02 and goes on filing as a 100-share subsidiary;
        # NEW's first count comes later. At no run does OLD hold XYZ after
        # 03-02; once NEW's count is known it does.
        old, new = "0000000901", "0000000902"
        listings = [
            _listing(old, "XYZ", date(2015, 1, 2)),
            _listing(new, "XYZ", date(2026, 3, 2)),
        ]
        facts = [
            _shares(old, date(2026, 1, 31), 50000000, date(2026, 2, 5)),
            _shares(old, date(2026, 4, 30), 100, date(2026, 5, 6)),
            _shares(new, date(2026, 7, 31), 50100000, date(2026, 8, 5)),
        ]
        for run_day in (date(2026, 4, 1), date(2026, 6, 1)):
            resolver = ListingResolver(listings, _evidence(facts, as_of=run_day))
            assert resolver.resolve("XYZ", date(2026, 3, 10)) is None
        resolver = ListingResolver(listings, _evidence(facts, as_of=date(2026, 9, 1)))
        assert resolver.resolve("XYZ", date(2026, 3, 10)) in (None, new)
        assert resolver.resolve("XYZ", date(2026, 2, 27)) == old

    def test_a_successor_whose_count_is_far_from_the_holders_stays_disputed(self) -> None:
        # A holder that stopped reporting, but a claimant whose count is not
        # the exchanged float: not proof of a successor.
        facts = [NAVI_FACTS[0], _shares(NAVIENT_HOLDINGS, date(2026, 9, 30), 300000000, NAVI_KNOWN)]
        resolver = ListingResolver(NAVI_LISTINGS, _evidence(facts, as_of=date(2026, 12, 5)))
        assert resolver.resolve("NAVI", date(2026, 11, 2)) is None
        assert resolver.report.disputed_spans == 1

    def test_a_smaller_count_from_another_cover_page_proves_no_subsidiary(self) -> None:
        # GS Acquisition Holdings II lists GSAH from 2020-08-14 while Vertiv's
        # rows still name it: Vertiv's count is larger, but no cover page
        # reported both, so the claim stays disputed (never Vertiv's bars).
        vertiv, spac = "0001674101", "0001809987"
        resolver = ListingResolver(
            [
                _listing(vertiv, "GSAH", date(2019, 8, 6), "Class A Common Stock"),
                _listing(spac, "GSAH", date(2020, 8, 14), "Class A Common Stock"),
            ],
            _evidence(
                [
                    _shares(vertiv, date(2020, 7, 31), 342000000, date(2020, 8, 5)),
                    _shares(spac, date(2020, 8, 10), 75000000, date(2020, 8, 14)),
                    _shares(vertiv, date(2026, 7, 31), 381000000, date(2026, 8, 5)),
                ]
            ),
        )
        assert resolver.resolve("GSAH", date(2021, 1, 4)) is None
        assert resolver.report.disputed_spans == 1

    def test_the_parent_keeps_its_ticker_from_the_subsidiarys_first_day(self) -> None:
        # #4102: Spire's SR, listed by Laclede Gas from 2023-04-25 (no bar
        # since). Both reported a count for 2023-01-27 (the combined cover
        # page), so the parent keeps SR at once, before its next 10-Q.
        for run_day, facts in ((date(2023, 4, 26), SR_FACTS[:2]), (RUN_DAY, SR_FACTS)):
            resolver = ListingResolver(SR_LISTINGS, _evidence(facts, as_of=run_day))
            assert resolver.resolve("SR", date(2023, 4, 24)) == SPIRE
            assert resolver.resolve("SR", date(2023, 4, 25)) == SPIRE
            assert resolver.resolve("SR", min(run_day, date(2026, 9, 15))) == SPIRE
            assert resolver.symbols(SPIRE_MO, date(2023, 1, 3), run_day) == []

    def test_a_holding_company_successor_takes_the_ticker_from_its_first_listing_day(
        self,
    ) -> None:
        # #4102: Navient Holdings lists NAVI from 2026-11-02 and reports a
        # count for 2026-09-30; the old Navient reports none for that date or
        # later. The newer registrant holds NAVI from its first listing day.
        resolver = ListingResolver(NAVI_LISTINGS, _evidence(NAVI_FACTS, as_of=date(2026, 12, 5)))
        assert resolver.resolve("NAVI", date(2026, 10, 30)) == NAVIENT
        assert resolver.resolve("NAVI", date(2026, 11, 2)) == NAVIENT_HOLDINGS
        assert resolver.resolve("NAVI", date(2026, 12, 4)) == NAVIENT_HOLDINGS
        assert resolver.report.disputed_spans == 0
        assert resolver.report.successor_spans == 1

    def test_a_count_known_after_the_run_settles_nothing(self) -> None:
        # No look-ahead: on 2026-11-03 Navient Holdings' first count (known
        # 2026-11-04) is not yet known, so the claim is still disputed.
        resolver = ListingResolver(NAVI_LISTINGS, _evidence(NAVI_FACTS, as_of=date(2026, 11, 3)))
        assert resolver.resolve("NAVI", date(2026, 10, 30)) == NAVIENT
        assert resolver.resolve("NAVI", date(2026, 11, 2)) is None
        assert resolver.report.disputed_spans == 1

    def test_a_holder_class_with_no_count_of_its_own_yields_to_a_reporting_successor(
        self,
    ) -> None:
        # #4102: Liberty Media's Liberty Live tracking stock (LLYVA), split off
        # into Liberty Live Holdings. Liberty Media files on (other classes),
        # but its LLYVA class reports no count; the new registrant does.
        tracking, holdings = "0001560385:series-a-liberty-live-common-stock", "0002078416"
        resolver = ListingResolver(
            [
                _listing(tracking, "LLYVA", date(2023, 11, 3), "Series A Liberty Live Common"),
                _listing(holdings, "LLYVA", date(2025, 11, 13)),
                _listing(holdings, "LLYVA", date(2026, 2, 26), "Series A Liberty Live Group"),
            ],
            _evidence(
                [
                    _shares(
                        "0001560385:series-b-liberty-siriusxm-common-stock",
                        date(2026, 7, 31),
                        2381188,
                        date(2026, 8, 6),
                    ),
                    _shares(holdings, date(2026, 7, 31), 25573685, date(2026, 8, 6)),
                ]
            ),
        )
        assert resolver.resolve("LLYVA", date(2025, 11, 12)) == tracking
        assert resolver.resolve("LLYVA", date(2026, 9, 15)) == holdings

    def test_a_claimant_with_no_count_never_takes_a_reporting_holders_ticker(self) -> None:
        # #4102: Liberty Media's late 10-Q of 2023-08-04 (a repair successor
        # id) still lists BATRA after the split-off; Atlanta Braves Holdings
        # holds it and reports its own count since.
        braves, late = "0001958140", "0001560385@2023-08-04"
        resolver = ListingResolver(
            [
                _listing(braves, "BATRA", date(2023, 7, 28), "Series A common stock"),
                _listing(late, "BATRA", date(2023, 8, 4), "Series A Liberty Braves Common Stock"),
            ],
            _evidence([_shares(braves, date(2026, 7, 31), 10318187, date(2026, 8, 5))]),
        )
        assert resolver.resolve("BATRA", date(2026, 9, 15)) == braves
        assert resolver.symbols(late, date(2023, 8, 1), date(2026, 9, 30)) == []
        assert resolver.report.disputed_spans == 0

    def test_a_same_day_tie_goes_to_the_only_security_reporting_a_count(self) -> None:
        # #4102: BATRK, listed on 2023-08-04 by both Atlanta Braves Holdings'
        # Series C and Liberty Media's late 10-Q (a repair successor id).
        braves_c, late = "0001958140:series-c-common-stock", "0001560385@2023-08-04-2"
        listings = [
            _listing(late, "BATRK", date(2023, 8, 4), "Series C Liberty Braves Common Stock"),
            _listing(braves_c, "BATRK", date(2023, 8, 4), "Series C common stock"),
        ]
        facts = [_shares(braves_c, date(2026, 7, 31), 52871959, date(2026, 8, 5))]
        resolver = ListingResolver(listings, _evidence(facts))
        assert resolver.resolve("BATRK", date(2026, 9, 15)) == braves_c
        assert resolver.report.ambiguous_spans == 0
        # With no count on either side the tie stands.
        assert ListingResolver(listings, _evidence([])).resolve("BATRK", date(2026, 9, 15)) is None

    def test_the_run_row_names_every_live_ticker_left_to_no_one(self) -> None:
        # #4102: a disputed claim still live on the run's day names its ticker;
        # a settled one does not.
        disputed = ListingResolver(MGEE_LISTINGS, _evidence(UNPROVEN_FACTS))
        assert disputed.report.unassigned == ("MGEE",)
        assert "live spans no one holds: MGEE" in disputed.report.summary()
        settled = ListingResolver(MGEE_LISTINGS, _evidence(MGEE_FACTS))
        assert settled.report.unassigned == ()
        assert "live spans no one holds: none" in settled.report.summary()

    def test_the_verdict_does_not_turn_on_which_company_filed_last(self) -> None:
        later = _shares(MGE, date(2026, 8, 31), 17347894, date(2026, 9, 3))
        resolver = ListingResolver(MGEE_LISTINGS, _evidence([*MGEE_FACTS, later]))
        assert resolver.resolve("MGEE", date(2026, 9, 15)) == MGEE
        assert resolver.report.disputed_spans == 0

    def test_a_disputed_claim_stops_shadowing_when_the_claimant_moves_on(self) -> None:
        listings = [*MGEE_LISTINGS, _listing(MGE, "MGEX", date(2026, 6, 1), "Common Stock")]
        resolver = ListingResolver(listings, _evidence(UNPROVEN_FACTS))
        assert resolver.resolve("MGEE", date(2026, 5, 1)) is None
        assert resolver.resolve("MGEE", date(2026, 7, 1)) == MGEE

    def test_a_disputed_claim_waits_for_the_holder_to_move_off_the_ticker(self) -> None:
        # Aaron's SpinCo lists AAN from 2021-02-23; Aaron's Holdings, still
        # filing, moves to PRG on 2021-02-25. The spin-off holds AAN from then.
        holdings, spinco = "0001808834", "0001821393"
        resolver = ListingResolver(
            [
                _listing(holdings, "AAN", date(2020, 10, 29), "Common Stock"),
                _listing(holdings, "PRG", date(2021, 2, 25), "Common Stock"),
                _listing(spinco, "AAN", date(2021, 2, 23), "Common Stock"),
            ],
            _evidence(
                [
                    _shares(spinco, date(2021, 2, 19), 33000000, date(2021, 2, 23)),
                    _shares(spinco, date(2024, 7, 31), 31000000, date(2024, 8, 5)),
                    _shares(holdings, date(2026, 7, 24), 39000000, date(2026, 7, 29)),
                ]
            ),
        )
        assert resolver.resolve("AAN", date(2021, 2, 23)) is None
        assert resolver.resolve("AAN", date(2021, 2, 25)) == spinco
        assert resolver.resolve("AAN", date(2022, 1, 14)) == spinco
        assert resolver.symbols(spinco, date(2021, 1, 4), date(2021, 2, 24)) == []
        assert resolver.symbols(spinco, date(2021, 1, 4), date(2021, 3, 31)) == ["AAN"]
        assert resolver.report.disputed_spans == 1

    def test_a_holder_leaving_later_never_hands_its_earlier_bars_to_the_claimant(self) -> None:
        # Were AEP delisted in 2027, AEP Texas would take AEP only from then;
        # the sessions before are unassigned, no longer AEP's on proof.
        ends = [_ended(AEP, "AEP", "Common Stock", date(2027, 3, 1), valid_from=date(2025, 2, 13))]
        facts = [*AEP_FACTS, _shares(AEP, date(2027, 2, 15), 545000000, date(2027, 2, 20))]
        resolver = ListingResolver(AEP_LISTINGS, _evidence(facts, ends, date(2027, 6, 1)))
        assert resolver.resolve("AEP", date(2026, 7, 29)) == AEP
        assert resolver.resolve("AEP", date(2026, 9, 15)) is None
        assert resolver.resolve("AEP", date(2027, 3, 1)) == AEP_TEXAS
        assert resolver.report.disputed_spans == 1

    def test_a_holding_company_successor_takes_the_ticker_after_the_old_common_is_delisted(
        self,
    ) -> None:
        # NorthWestern Energy Group (2023 reorganization): the old company's
        # common was delisted by a 25-NSE before the group's first listing.
        nwe, group = "0000073088", "0001993004"
        resolver = ListingResolver(
            [
                _listing(nwe, "NWE", date(2019, 7, 23), "Common stock"),
                _listing(nwe, "NWE", date(2020, 10, 21), "Common stock"),
                _listing(group, "NWE", date(2023, 10, 26), "Common stock"),
            ],
            _evidence(
                [
                    _shares(nwe, date(2023, 10, 20), 61242238, date(2023, 10, 26)),
                    _shares(group, date(2023, 10, 20), 61242238, date(2023, 10, 26)),
                    _shares(group, date(2026, 7, 24), 61517850, date(2026, 7, 29)),
                ],
                [
                    _ended(
                        nwe, "NWE", "Common stock", date(2023, 10, 9), valid_from=date(2020, 10, 21)
                    )
                ],
            ),
        )
        assert resolver.resolve("NWE", date(2023, 10, 6)) == nwe
        # #819: the old common ends at its delisting; the group's bars
        # before its first listing (2023-10-26) are unassigned, never the
        # old company's.
        assert resolver.resolve("NWE", date(2023, 10, 25)) is None
        assert resolver.resolve("NWE", date(2024, 1, 16)) == group
        assert resolver.report.co_registrant_spans == 0
        assert resolver.report.disputed_spans == 0

    def test_a_successor_takes_the_ticker_once_the_old_company_is_quiet(self) -> None:
        # Xerox Holdings (2019): the old registrant's last share count was
        # filed before the new one's first listing.
        old, new = "0000108772", "0001770450"
        resolver = ListingResolver(
            [
                _listing(old, "XRX", date(2019, 8, 6), "Common Stock, $1 par value"),
                _listing(new, "XRX", date(2019, 11, 6), "Common Stock, $1 par value"),
            ],
            _evidence(
                [
                    _shares(old, date(2019, 7, 31), 221283933, date(2019, 8, 6)),
                    _shares(new, date(2019, 10, 31), 216188261, date(2019, 11, 6)),
                    _shares(new, date(2026, 7, 31), 131314511, date(2026, 8, 6)),
                ]
            ),
        )
        assert resolver.resolve("XRX", date(2022, 1, 14)) == new
        assert resolver.report.disputed_spans == 0

    def test_an_early_successor_listing_waits_for_the_old_company_to_go_quiet(self) -> None:
        # First Seacoast's second step: the new company lists FSEA from
        # 2022-09-13, the old one files until 2023-03-24 and then stops.
        old, new = "0001769267", "0001943802"
        resolver = ListingResolver(
            [
                _listing(old, "FSEA", date(2019, 8, 13), "Common Stock"),
                _listing(new, "FSEA", date(2022, 9, 13), "Common Stock"),
            ],
            _evidence(
                [  # the same count on the same day, but the old one went quiet
                    _shares(old, date(2023, 3, 14), 5075345, date(2023, 3, 24)),
                    _shares(new, date(2023, 3, 14), 5075345, date(2023, 3, 24)),
                    _shares(new, date(2026, 8, 3), 4704425, date(2026, 8, 7)),
                ]
            ),
        )
        assert resolver.resolve("FSEA", date(2022, 9, 12)) == old
        assert resolver.resolve("FSEA", date(2022, 12, 15)) is None
        assert resolver.resolve("FSEA", date(2023, 3, 27)) == new

    def test_a_holder_whose_common_was_delisted_loses_the_ticker_though_it_still_files(
        self,
    ) -> None:
        # Crane: the old registrant's common had a 25-NSE in 2022 and the
        # company still files; the new Crane Co takes CR as before.
        old, new = "0000025445", "0001944013"
        resolver = ListingResolver(
            [
                _listing(old, "CR", date(2019, 7, 30), "Common Stock"),
                _listing(new, "CR", date(2022, 12, 15), "Common Stock"),
            ],
            _evidence(
                [
                    _shares(old, date(2026, 7, 31), 57561304, date(2026, 8, 5)),
                    _shares(new, date(2026, 7, 29), 57800356, date(2026, 7, 31)),
                ],
                [
                    _ended(
                        old, "CR", "Common Stock", date(2022, 5, 27), valid_from=date(2019, 7, 30)
                    )
                ],
            ),
        )
        assert resolver.resolve("CR", date(2024, 1, 16)) == new

    def test_without_evidence_on_the_holder_the_newer_company_still_wins(self) -> None:
        assert ListingResolver(AEP_LISTINGS).resolve("AEP", date(2026, 9, 15)) == AEP_TEXAS
        only_claimant = _evidence([AEP_FACTS[2]])
        resolver = ListingResolver(AEP_LISTINGS, only_claimant)
        assert resolver.resolve("AEP", date(2026, 9, 15)) == AEP_TEXAS
        assert resolver.report.co_registrant_spans == 0

    def test_registrant_evidence_reads_shares_and_delisted_equity_listings(self) -> None:
        evidence = registrant_evidence(
            [
                *AEP_FACTS,
                _shares("0000000001:class-b", date(2020, 1, 2), 5, date(2020, 1, 3)),
                {**_shares(AEP, date(2027, 1, 2), 9, date(2027, 1, 2)), "fact_name": "revenue"},
            ],
            [
                _ended(
                    "0000000001:class-a",
                    "XA",
                    "Class A Common Stock",
                    date(2021, 1, 4),
                    end_session=date(2020, 12, 31),
                ),
                _ended("0000000001", "XA", "5.25% Notes due 2030", date(2022, 1, 4)),
                _ended("0000000001", "XA", "Common Stock", date(2023, 1, 4), "transferred"),
            ],
            as_of=RUN_DAY,
            quiet_after_days=180,
            transfer_window_sessions=5,
        )
        assert evidence.last_filed[AEP] == date(2026, 7, 30)
        assert evidence.same_count(AEP, AEP_TEXAS, date(2026, 7, 30))
        assert not evidence.same_count(AEP, AEP_TEXAS, date(2027, 2, 1))
        assert evidence.left_on(AEP, date(1994, 5, 16)) is None
        assert evidence.delisted_on == {"0000000001:class-a": (date(2021, 1, 4),)}
        assert evidence.delisted_listings == {
            "0000000001:class-a": ((date(1994, 1, 3), "XA", date(2021, 1, 4)),)
        }
        # #847: the last bar of each delisted listing, and the stop window.
        assert evidence.last_bars == {
            ("0000000001:class-a", date(1994, 1, 3), "XA"): date(2020, 12, 31)
        }
        assert evidence.stop_after_sessions == 5
        # quiet: no share count for more than 180 days before the run
        assert evidence.left_on("0000000001:class-b", date(2019, 1, 2)) == date(2020, 1, 4)
        assert evidence.left_on("0000000001:class-a", date(2019, 1, 2)) == date(2020, 1, 4)
        assert evidence.left_on("0000000001:class-a", date(2020, 6, 1)) == date(2020, 1, 4)

    def test_a_leaving_day_is_never_before_the_form_25_is_accepted(self) -> None:
        # quant-auditor on #830: a stated effective day before the filing's
        # acceptance would end sessions before anyone knew of the Form 25.
        row = {
            **_ended("0000000001", "XA", "Common Stock", date(2021, 1, 4)),
            "delisting_filed_at": datetime(2021, 1, 8, 21, tzinfo=UTC),
        }
        evidence = registrant_evidence(
            [], [row], as_of=RUN_DAY, quiet_after_days=180, transfer_window_sessions=5
        )
        assert evidence.delisted_on == {"0000000001": (date(2021, 1, 9),)}


class TestOwnDelisting:
    """#819: a span ends at its own delisting, so a reused ticker never
    prices a delisted security; a later row of the ticker keeps it."""

    def test_a_reused_ticker_never_prices_a_delisted_security(self) -> None:
        # Eagle Bulk (EGLE) merged into Star Bulk; its NYSE listing (from
        # 2023-03-10, after a move from NASDAQ) was delisted from
        # 2024-04-19. Alpaca served another equity's EGLE bars from 2025.
        egle = "0001322439"
        resolver = ListingResolver(
            [
                _listing(egle, "EGLE", date(2020, 3, 12), "Common Stock"),
                _listing(egle, "EGLE", date(2023, 3, 10), "Common Stock"),
            ],
            _evidence(
                [_shares(egle, date(2024, 2, 23), 10000000, date(2024, 3, 1))],
                [
                    _ended(
                        egle,
                        "EGLE",
                        "Common Stock",
                        date(2024, 4, 19),
                        valid_from=date(2023, 3, 10),
                    )
                ],
            ),
        )
        assert resolver.resolve("EGLE", date(2024, 4, 18)) == egle
        for session in (date(2024, 4, 19), date(2025, 4, 16), date(2026, 10, 2)):
            assert resolver.resolve("EGLE", session) is None
            assert not resolver.holds(egle, session)
        assert resolver.holds(egle, date(2024, 4, 18))
        assert resolver.symbols(egle, date(2024, 5, 1), date(2026, 10, 2)) == []
        assert resolver.symbols(egle, date(2024, 4, 1), date(2026, 10, 2)) == ["EGLE"]
        assert resolver.report.ended_spans == 1
        assert "1 spans ended at their own delisting" in resolver.report.summary()

    def test_a_delisted_holder_never_hands_its_ticker_back_to_an_older_company(self) -> None:
        older, dead = "0000000001", "0000000002"
        resolver = ListingResolver(
            [
                _listing(older, "REUSE", date(2005, 1, 3), "Common Stock"),
                _listing(dead, "REUSE", date(2018, 3, 1), "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        dead, "REUSE", "Common Stock", date(2021, 6, 1), valid_from=date(2018, 3, 1)
                    )
                ],
            ),
        )
        assert resolver.resolve("REUSE", date(2017, 1, 3)) == older
        assert resolver.resolve("REUSE", date(2020, 1, 2)) == dead
        assert resolver.resolve("REUSE", date(2022, 1, 3)) is None

    def test_a_successor_listed_before_the_delisting_keeps_the_ticker(self) -> None:
        # DraftKings' 2022 reorganization: the new company lists DKNG from
        # 2022-05-06, the old one's Form 25 takes effect 2022-05-15. The
        # newer span holds DKNG; the old one's end never shadows it.
        old, new = "0001772757", "0001883685"
        resolver = ListingResolver(
            [
                _listing(old, "DKNG", date(2020, 11, 13), "Class A common stock"),
                _listing(new, "DKNG", date(2022, 5, 6), "Class A Common Stock"),
            ],
            _evidence(
                [_shares(new, date(2026, 7, 31), 490000000, date(2026, 8, 5))],
                [
                    _ended(
                        old,
                        "DKNG",
                        "Class A Common Stock",
                        date(2022, 5, 15),
                        valid_from=date(2020, 11, 13),
                    )
                ],
            ),
        )
        assert resolver.resolve("DKNG", date(2022, 5, 5)) == old
        assert resolver.resolve("DKNG", date(2022, 5, 16)) == new
        assert resolver.resolve("DKNG", date(2026, 9, 30)) == new

    def test_a_new_company_takes_a_dead_ticker_only_from_its_own_listing(self) -> None:
        # MRLN: Marlin delisted 2022; Bleichroeder lists MRLN from
        # 2026-05-15. The flat 2024 bars belong to neither.
        marlin, bleichroeder = "0001260968", "0002028707:common-stock"
        resolver = ListingResolver(
            [
                _listing(marlin, "MRLN", date(2020, 3, 13), "Common Stock"),
                _listing(bleichroeder, "MRLN", date(2026, 5, 15), "Common Stock"),
            ],
            _evidence(
                [_shares(marlin, date(2021, 10, 22), 12026394, date(2021, 10, 29))],
                [
                    _ended(
                        marlin,
                        "MRLN",
                        "Common Stock",
                        date(2022, 1, 30),
                        valid_from=date(2020, 3, 13),
                    )
                ],
            ),
        )
        assert resolver.resolve("MRLN", date(2022, 1, 28)) == marlin
        assert resolver.resolve("MRLN", date(2024, 12, 2)) is None
        assert resolver.resolve("MRLN", date(2026, 5, 15)) == bleichroeder

    def test_a_renamed_security_loses_its_old_ticker_at_the_delisting(self) -> None:
        # Old IAC (now Match Group): its IAC common was delisted from
        # 2020-07-10 and its MTCH row starts 2020-08-10; the new IAC lists
        # IAC from 2020-08-10. The new IAC's July bars are nobody's.
        old, new = "0000891103", "0001800227"
        resolver = ListingResolver(
            [
                _listing(old, "IAC", date(2019, 8, 8), "Common Stock"),
                _listing(old, "MTCH", date(2020, 8, 10), "Common Stock"),
                _listing(new, "IAC", date(2020, 8, 10), "Common stock"),
            ],
            _evidence(
                [_shares(old, date(2026, 7, 31), 229550985, date(2026, 8, 5))],
                [
                    _ended(
                        old, "IAC", "Common Stock", date(2020, 7, 10), valid_from=date(2019, 8, 8)
                    )
                ],
            ),
        )
        assert resolver.resolve("IAC", date(2020, 7, 9)) == old
        assert resolver.resolve("IAC", date(2020, 7, 13)) is None
        assert resolver.resolve("IAC", date(2020, 8, 10)) == new
        assert resolver.resolve("MTCH", date(2020, 8, 10)) == old

    def test_a_later_row_of_the_ticker_keeps_the_span_through_an_old_form_25(self) -> None:
        # Citigroup (causes 3): an undated snapshot listing of C, a 2012
        # Form 25 against it, and the first cover page in 2019. C traded
        # throughout; its 2016-2019 bars stay.
        citi = "0000831001"
        resolver = ListingResolver(
            [
                _listing(citi, "C", date(1994, 1, 13)),
                _listing(citi, "C", date(2019, 8, 1), "Common Stock, par value $.01 per share"),
            ],
            _evidence(
                [_shares(citi, date(2026, 7, 31), 1800000000, date(2026, 8, 5))],
                [
                    _ended(
                        citi, "C", "Common Stock", date(2012, 12, 28), valid_from=date(1994, 1, 13)
                    )
                ],
            ),
        )
        assert resolver.resolve("C", date(2016, 1, 4)) == citi
        assert resolver.resolve("C", date(2026, 9, 30)) == citi
        assert resolver.report.ended_spans == 0
        assert resolver.report.kept_spans == 1
        assert "1 kept through one by a later row" in resolver.report.summary()

    def test_a_reorganized_security_with_a_new_row_keeps_its_ticker(self) -> None:
        # CMPR (#820): a reorganization's Form 25 ends the old shares'
        # listing from 2019-12-13; the same ticker's new row starts later.
        # The span runs on, through the sessions before the new row.
        cimpress = "0001262976"
        listings = [
            _listing(cimpress, "CMPR", date(2019, 8, 7), "Ordinary Shares"),
            _listing(cimpress, "CMPR", date(2020, 2, 5), "Ordinary Shares"),
        ]
        ends = [
            _ended(
                cimpress, "CMPR", "Ordinary Shares", date(2019, 12, 13), valid_from=date(2019, 8, 7)
            )
        ]
        facts = [_shares(cimpress, date(2026, 7, 31), 25000000, date(2026, 8, 5))]
        resolver = ListingResolver(listings, _evidence(facts, ends))
        assert resolver.resolve("CMPR", date(2019, 12, 20)) == cimpress
        assert resolver.resolve("CMPR", date(2026, 9, 30)) == cimpress
        # Without the new row (before #820), the span ends at the delisting.
        alone = ListingResolver(listings[:1], _evidence(facts, ends))
        assert alone.resolve("CMPR", date(2019, 12, 20)) is None

    def test_a_delisted_co_registrant_never_blanks_the_holders_ticker(self) -> None:
        # code-review on #830: AEP Texas never held AEP (co-registrant); its
        # own listing's delisting must not shadow AEP from then on.
        ends = [
            _ended(
                AEP_TEXAS,
                "AEP",
                "Common Stock",
                date(2026, 9, 1),
                valid_from=date(2026, 7, 30),
            )
        ]
        resolver = ListingResolver(AEP_LISTINGS, _evidence(AEP_FACTS, ends))
        assert resolver.report.co_registrant_spans == 1
        assert resolver.resolve("AEP", date(2026, 9, 15)) == AEP
        assert resolver.report.ended_spans == 0

    def test_a_later_placeholder_row_never_hands_the_ticker_back(self) -> None:
        # code-review on #830: a delisted shell keeps filing with trading
        # symbol "None"; the older company does not get REUSE back then.
        older, dead = "0000000001", "0000000002"
        resolver = ListingResolver(
            [
                _listing(older, "REUSE", date(2005, 1, 3), "Common Stock"),
                _listing(dead, "REUSE", date(2018, 3, 1), "Common Stock"),
                _listing(dead, "None", date(2022, 3, 1), "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        dead,
                        "REUSE",
                        "Common Stock",
                        date(2021, 6, 1),
                        valid_from=date(2018, 3, 1),
                    )
                ],
            ),
        )
        assert resolver.resolve("REUSE", date(2021, 6, 1)) is None
        assert resolver.resolve("REUSE", date(2023, 1, 3)) is None

    def test_a_delisted_typo_listing_never_ends_the_held_tickers_span(self) -> None:
        # code-review on #830: the dropped typo row shares its day with the
        # held ticker's row; its delisting must not end FutureFuel's FF.
        day = date(2024, 5, 10)
        resolver = ListingResolver(
            [
                _listing("0001337298", "FF", date(2020, 8, 7), "Common Stock"),
                _listing("0001337298", "F", day, "Common Stock"),
                _listing("0001337298", "FF", day, "Common Stock"),
            ],
            _evidence(
                [],
                [_ended("0001337298", "F", "Common Stock", date(2024, 6, 1), valid_from=day)],
            ),
        )
        assert resolver.resolve("FF", date(2024, 7, 1)) == "0001337298"
        assert resolver.report.ended_spans == 0

    def test_the_cut_acts_only_from_the_effective_day(self) -> None:
        # No look-ahead: the Form 25 is accepted before its effective day,
        # and every session before that day keeps its mapping.
        dead = "0000000002"
        listings = [_listing(dead, "GONE", date(2018, 3, 1), "Common Stock")]
        ends = [_ended(dead, "GONE", "Common Stock", date(2021, 6, 1), valid_from=date(2018, 3, 1))]
        with_end = ListingResolver(listings, _evidence([], ends))
        without = ListingResolver(listings, _evidence([]))
        sessions = [date(y, m, 1) for y in range(2018, 2022) for m in range(1, 13)]
        for session in (s for s in sessions if s < date(2021, 6, 1)):
            assert with_end.resolve("GONE", session) == without.resolve("GONE", session)

    SOTHEBYS = "0000823094"

    def _sothebys(self, last_bar: date | None, later: date) -> ListingResolver:
        # #847: Sotheby's went private (25-NSE 2019-10-03, effective 10-13;
        # last bar 10-02) but filed a cover page for its debt on 2019-11-12
        # naming BID; another issuer lists BID in 2026.
        sid, listed = self.SOTHEBYS, date(2019, 7, 30)
        return ListingResolver(
            [
                _listing(sid, "BID", listed, "Common Stock"),
                _listing(sid, "BID", later, "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        sid,
                        "BID",
                        "Common Stock",
                        date(2019, 10, 13),
                        valid_from=listed,
                        end_session=last_bar,
                    )
                ],
            ),
        )

    def test_a_cover_page_after_the_line_stopped_never_keeps_the_span(self) -> None:
        resolver = self._sothebys(date(2019, 10, 2), date(2019, 11, 12))
        assert resolver.resolve("BID", date(2019, 10, 2)) == self.SOTHEBYS
        assert resolver.resolve("BID", date(2019, 10, 14)) is None
        assert resolver.resolve("BID", date(2026, 7, 20)) is None
        assert not resolver.holds(self.SOTHEBYS, date(2026, 7, 20))
        assert (resolver.report.ended_spans, resolver.report.kept_spans) == (1, 0)
        assert resolver.report.stopped_spans == 1
        assert "1 spans ended at a stopped line despite a later row" in (resolver.report.summary())

    def test_a_relisting_after_a_long_gap_is_cut_too(self) -> None:
        # Accepted cost (spec rule 7, #847): a bar gap cannot tell a real
        # relisting after months off-exchange from a cover page filed after
        # going private; the span is cut and counted, and the repair's dry
        # run lists its later bars for the owner to review.
        resolver = self._sothebys(date(2019, 10, 2), date(2021, 3, 1))
        assert resolver.resolve("BID", date(2021, 6, 1)) is None
        assert resolver.report.stopped_spans == 1

    def test_a_row_within_the_transfer_window_of_the_last_bar_still_keeps_it(self) -> None:
        # Five sessions strictly between the last bar and the next row: the
        # line may still have traded (a relisting the session after the
        # Form 25 took effect, #835).
        resolver = self._sothebys(date(2019, 10, 2), date(2019, 10, 10))
        assert resolver.resolve("BID", date(2026, 7, 20)) == self.SOTHEBYS
        assert (resolver.report.ended_spans, resolver.report.kept_spans) == (0, 1)

    def test_a_row_after_more_than_the_window_ends_the_span(self) -> None:
        resolver = self._sothebys(date(2019, 10, 2), date(2019, 10, 11))  # six between
        assert resolver.resolve("BID", date(2026, 7, 20)) is None

    def test_without_a_last_bar_the_later_row_still_keeps_it(self) -> None:
        # No bar evidence (a listing before the store's first bar): as before.
        resolver = self._sothebys(None, date(2019, 11, 12))
        assert resolver.resolve("BID", date(2026, 7, 20)) == self.SOTHEBYS

    def test_a_new_issuer_of_the_dead_ticker_takes_it(self) -> None:
        sid, listed = self.SOTHEBYS, date(2019, 7, 30)
        resolver = ListingResolver(
            [
                _listing(sid, "BID", listed, "Common Stock"),
                _listing(sid, "BID", date(2019, 11, 12), "Common Stock"),
                _listing("0002000001", "BID", date(2026, 7, 1), "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        sid,
                        "BID",
                        "Common Stock",
                        date(2019, 10, 13),
                        valid_from=listed,
                        end_session=date(2019, 10, 2),
                    )
                ],
            ),
        )
        assert resolver.resolve("BID", date(2026, 7, 20)) == "0002000001"

    def test_the_stopped_cut_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: every session before the effective day keeps its
        # mapping, with or without the stop.
        stopped = self._sothebys(date(2019, 10, 2), date(2019, 11, 12))
        kept = self._sothebys(None, date(2019, 11, 12))
        day = date(2019, 7, 30)
        while day < date(2019, 10, 13):
            assert stopped.resolve("BID", day) == kept.resolve("BID", day), day
            day += timedelta(days=1)

    SEAGATE = "0001137789"

    def _seagate(self, first_last_bar: date = date(2016, 1, 29)) -> ListingResolver:
        # #943, the owner's store's facts: Seagate's untitled snapshot row
        # lists STX from 2002-10-11; the 2010 Cayman->Ireland 25-NSE
        # (effective 2010-07-12) ends it, and its last bar before the next
        # row is 2016-01-29 (the store's bars start 2016-01-04 and have a
        # hole to 2019-10); cover pages list STX from 2019-11-01, 2021-06-01
        # and 2021-08-06; the 2021 redomicile 25-NSE (effective 2021-05-28)
        # ends the 2019 row, last bar 2021-05-28. STX never stopped trading.
        sid, title = self.SEAGATE, "Ordinary Shares, par value $0.00001 per share"
        return ListingResolver(
            [
                _listing(sid, "STX", date(2002, 10, 11)),
                _listing(sid, "STX", date(2019, 11, 1), title),
                _listing(sid, "STX", date(2021, 6, 1), title),
                _listing(sid, "STX", date(2021, 8, 6), title),
            ],
            _evidence(
                [],
                [
                    _ended(
                        sid,
                        "STX",
                        "",
                        date(2010, 7, 12),
                        valid_from=date(2002, 10, 11),
                        end_session=first_last_bar,
                    ),
                    _ended(
                        sid,
                        "STX",
                        title,
                        date(2021, 5, 28),
                        valid_from=date(2019, 11, 1),
                        end_session=date(2021, 5, 28),
                    ),
                ],
            ),
        )

    WW = "0000105319"

    def _ww(self, last_bar: date | None, *, successor: bool = True) -> ListingResolver:
        # #3056: WW's old common last printed 2025-05-15, its 25-NSE was
        # filed 2025-07-03 (effective 07-13); the new equity printed under
        # WW from 07-07 and lists under its own id from 08-11.
        filed = datetime(2025, 7, 3, 16, 29, tzinfo=UTC)
        listed = date(2019, 8, 7)
        return ListingResolver(
            [
                _listing(self.WW, "WW", listed, "Common Stock"),
                *(
                    [_listing(f"{self.WW}@2025-08-11", "WW", date(2025, 8, 11), "Common Stock")]
                    if successor
                    else []
                ),
            ],
            _evidence(
                [],
                [
                    _ended(
                        self.WW,
                        "WW",
                        "Common Stock",
                        date(2025, 7, 13),
                        valid_from=listed,
                        end_session=date(2025, 7, 11),
                        delisting_filed_at=filed,
                    )
                ],
                filed_bars={} if last_bar is None else {(self.WW, date(2025, 7, 3)): last_bar},
            ),
        )

    def test_a_line_stopped_before_its_form_25_was_filed_ends_after_its_last_bar(self) -> None:
        resolver = self._ww(date(2025, 5, 15))
        assert resolver.resolve("WW", date(2025, 5, 15)) == self.WW
        assert resolver.resolve("WW", date(2025, 5, 16)) is None
        assert resolver.resolve("WW", date(2025, 7, 7)) is None
        assert resolver.resolve("WW", date(2025, 8, 11)) == f"{self.WW}@2025-08-11"
        assert resolver.report.ended_spans == 1

    @pytest.mark.parametrize("last_bar", [None, date(2025, 6, 26), date(2025, 7, 2)])
    def test_a_line_trading_within_the_window_of_its_filing_keeps_the_effective_day(
        self, last_bar: date | None
    ) -> None:
        # Five sessions strictly between 06-26 and 07-07 (07-03 is a session,
        # 07-04 a holiday): within the window, so no stop; no bar evidence
        # keeps the effective-day cut as before.
        resolver = self._ww(last_bar)
        assert resolver.resolve("WW", date(2025, 7, 11)) == self.WW
        assert resolver.resolve("WW", date(2025, 7, 14)) is None

    def test_a_halted_line_with_no_successor_keeps_its_own_last_prints(self) -> None:
        # quant-auditor on #3064: a halt longer than the window that lifts
        # before the effective day (a crash after it) stays the old line's;
        # only a later successor of its company shows the prints are not.
        resolver = self._ww(date(2025, 5, 15), successor=False)
        assert resolver.resolve("WW", date(2025, 7, 7)) == self.WW
        assert resolver.resolve("WW", date(2025, 7, 11)) == self.WW
        assert resolver.resolve("WW", date(2025, 7, 14)) is None

    def test_the_stopped_before_filing_cut_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: every session through the last bar keeps its owner.
        stopped, plain = self._ww(date(2025, 5, 15)), self._ww(None)
        for day in (date(2019, 8, 7), date(2023, 3, 1), date(2025, 5, 14), date(2025, 5, 15)):
            assert stopped.resolve("WW", day) == plain.resolve("WW", day) == self.WW

    def test_a_line_that_traded_past_its_form_25_never_stopped_at_it(self) -> None:
        # #943 root cause: a bar on or after the delisting's effective day
        # shows the line went on trading through it (Seagate's redomicile),
        # so a later bar hole before the next row is no stop: the span runs
        # on and keeps every bar, 2016 to 2026.
        resolver = self._seagate()
        for day in (date(2016, 1, 4), date(2018, 6, 1), date(2021, 5, 28), date(2026, 10, 2)):
            assert resolver.resolve("STX", day) == self.SEAGATE, day
            assert resolver.holds(self.SEAGATE, day), day
        assert resolver.report.stopped_spans == 0
        assert (resolver.report.ended_spans, resolver.report.kept_spans) == (0, 1)

    def test_a_last_bar_before_the_effective_day_still_stops_the_line(self) -> None:
        # The #847 cut is unchanged where the line's last bar precedes its
        # Form 25's effective day (Sotheby's, Valaris, MiMedx).
        resolver = self._seagate(first_last_bar=date(2010, 7, 9))
        assert resolver.resolve("STX", date(2016, 1, 4)) is None
        assert resolver.report.stopped_spans == 1

    def test_a_last_bar_on_the_effective_day_traded_through_it(self) -> None:
        resolver = self._seagate(first_last_bar=date(2010, 7, 12))
        assert resolver.resolve("STX", date(2016, 1, 4)) == self.SEAGATE

    def test_the_seagate_fix_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: before the 2010 effective day every session maps
        # the same whatever the last bar.
        through, stopped = self._seagate(), self._seagate(first_last_bar=date(2010, 7, 9))
        day = date(2002, 10, 11)
        while day < date(2010, 7, 12):
            assert through.resolve("STX", day) == stopped.resolve("STX", day) == self.SEAGATE
            day += timedelta(days=7)

    MIMEDX = "0001376339"
    MDXG_EFFECTIVE = date(2019, 3, 8)
    MDXG_RELISTED = date(2020, 11, 4)

    def _mimedx(
        self, accepted: frozenset[str] = frozenset(), last_bar: date | None = date(2018, 11, 7)
    ) -> ListingResolver:
        # #943, the issue's facts: MiMedx lists MDXG; Nasdaq delists it from
        # 2019-03-08 (last Nasdaq bar long before), it trades OTC (no Alpaca
        # bars) and relists on Nasdaq in November 2020 under the same id and
        # ticker, then trades to 2026. Sotheby's (#847) sits beside it.
        listed = date(2016, 3, 1)
        sothebys = self.SOTHEBYS
        return ListingResolver(
            [
                _listing(self.MIMEDX, "MDXG", listed, "Common Stock"),
                _listing(self.MIMEDX, "MDXG", self.MDXG_RELISTED, "Common Stock"),
                _listing(sothebys, "BID", date(2019, 7, 30), "Common Stock"),
                _listing(sothebys, "BID", date(2019, 11, 12), "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        self.MIMEDX,
                        "MDXG",
                        "Common Stock",
                        self.MDXG_EFFECTIVE,
                        valid_from=listed,
                        end_session=last_bar,
                    ),
                    _ended(
                        sothebys,
                        "BID",
                        "Common Stock",
                        date(2019, 10, 13),
                        valid_from=date(2019, 7, 30),
                        end_session=date(2019, 10, 2),
                    ),
                ],
            ),
            accepted_relistings=accepted,
        )

    def test_a_long_gap_relisting_is_cut_unless_the_owner_accepts_it(self) -> None:
        # #943: without the owner's list the #847 accepted cost holds, as on
        # the store: MiMedx loses its 2020-2026 bars.
        resolver = self._mimedx()
        assert resolver.resolve("MDXG", self.MDXG_RELISTED) is None
        assert not resolver.holds(self.MIMEDX, date(2026, 10, 2))
        assert resolver.report.stopped_spans == 2  # MiMedx and Sotheby's

    def test_an_accepted_relisting_keeps_its_span(self) -> None:
        # #943: `alpaca.accepted_relistings` lifts the stopped-line cut for
        # that id only: the span runs on as before #905, kept through its
        # delisting by the later row.
        resolver = self._mimedx(frozenset({self.MIMEDX}))
        for day in (self.MDXG_RELISTED, date(2023, 5, 1), date(2026, 10, 2)):
            assert resolver.resolve("MDXG", day) == self.MIMEDX, day
            assert resolver.holds(self.MIMEDX, day), day
        assert resolver.report.stopped_spans == 1  # Sotheby's only
        assert resolver.report.accepted_relistings == 1
        assert resolver.report.kept_spans == 1
        assert "1 kept through a stopped line by alpaca.accepted_relistings" in (
            resolver.report.summary()
        )

    def test_the_accepted_list_never_lifts_another_ids_cut(self) -> None:
        # The list keys on the security id: Sotheby's stays cut.
        resolver = self._mimedx(frozenset({self.MIMEDX}))
        assert resolver.resolve("BID", date(2026, 7, 20)) is None
        assert not resolver.holds(self.SOTHEBYS, date(2026, 7, 20))

    def test_a_listed_id_that_never_stopped_counts_nothing(self) -> None:
        # Listing an id whose line traded through changes nothing.
        resolver = self._mimedx(frozenset({self.MIMEDX}), last_bar=None)
        assert resolver.resolve("MDXG", date(2026, 10, 2)) == self.MIMEDX
        assert resolver.report.accepted_relistings == 0

    def test_the_accepted_list_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: before the Form 25's effective day every session
        # maps the same with or without the list, and with or without the
        # bar evidence.
        cut = self._mimedx()
        kept = self._mimedx(frozenset({self.MIMEDX}))
        silent = self._mimedx(last_bar=None)
        day = date(2016, 3, 1)
        while day < self.MDXG_EFFECTIVE:
            assert cut.resolve("MDXG", day) == kept.resolve("MDXG", day) == self.MIMEDX, day
            assert silent.resolve("MDXG", day) == self.MIMEDX, day
            day += timedelta(days=1)

    MINIM = "0001467761"

    def _minim(self, accepted: frozenset[str] = frozenset()) -> ListingResolver:
        # #943, the owner's store's facts: Minim lists MINM from 2021-08-16;
        # Nasdaq suspends it (last bar 2024-07-23) and its 25-NSE takes
        # effect 2024-11-03; a cover page names MINM on 2024-11-19; Nasdaq
        # trading resumes 2025-06-02 and the ticker becomes FIEE (row
        # 2025-07-28). A genuine relisting the stopped-line cut cannot tell.
        sid, title = self.MINIM, "Common Stock, $0.01 per share"
        return ListingResolver(
            [
                _listing(sid, "MINM", date(2021, 8, 16), title),
                _listing(sid, "MINM", date(2024, 11, 19), title),
                _listing(sid, "FIEE", date(2025, 7, 28), title),
            ],
            _evidence(
                [],
                [
                    _ended(
                        sid,
                        "MINM",
                        title,
                        date(2024, 11, 3),
                        valid_from=date(2021, 8, 16),
                        end_session=date(2024, 7, 23),
                    )
                ],
            ),
            accepted_relistings=accepted,
        )

    def test_minims_relisting_needs_the_owners_list(self) -> None:
        # #943 verdict: the 2025 MINM bars are Minim's own (Nasdaq resumed
        # 2025-06-02); the cut drops them, and listing the id keeps them.
        assert self._minim().resolve("MINM", date(2025, 6, 2)) is None
        kept = self._minim(frozenset({self.MINIM}))
        assert kept.resolve("MINM", date(2025, 6, 2)) == self.MINIM
        assert kept.resolve("MINM", date(2025, 7, 28)) is None
        assert kept.resolve("FIEE", date(2025, 7, 28)) == self.MINIM

    VALARIS = "0000314808"
    VALARIS_NEW = "0000314808:common-shares"

    def _valaris(self, last_bar: date | None = date(2020, 8, 14)) -> ListingResolver:
        # #921, the store's facts: Valaris lists VAL (Class A) from
        # 2019-08-01; a 25-NSE (filed 2020-09-04) delists the Class A from
        # 2020-09-14, last bar 2020-08-14; a Chapter 11 10-Q on 2020-10-29
        # writes `VAL*` (#844: read as VAL); the post-bankruptcy Common
        # Shares list VAL from 2021-08-03 under a new class id.
        listed = date(2019, 8, 1)
        return ListingResolver(
            [
                _listing(self.VALARIS, "VAL", listed, "Class A Ordinary Shares"),
                _listing(self.VALARIS, "VAL*", date(2020, 10, 29), "Class A Ordinary Shares"),
                _listing(self.VALARIS_NEW, "VAL", date(2021, 8, 3), "Common Shares"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        self.VALARIS,
                        "VAL",
                        "Class A Ordinary Shares",
                        date(2020, 9, 14),
                        valid_from=listed,
                        end_session=last_bar,
                    )
                ],
            ),
        )

    def test_a_footnoted_cover_page_after_a_form_25_never_keeps_the_span(self) -> None:
        # #921 cause 1: the `VAL*` row after the line stopped does not keep
        # the pre-bankruptcy span alive (the #847 stopped-line cut).
        resolver = self._valaris()
        assert resolver.resolve("VAL", date(2020, 8, 14)) == self.VALARIS
        assert resolver.resolve("VAL", date(2020, 9, 14)) is None
        assert resolver.resolve("VAL", date(2021, 6, 1)) is None
        assert not resolver.holds(self.VALARIS, date(2022, 1, 3))
        assert resolver.report.stopped_spans == 1

    def test_the_post_bankruptcy_class_takes_the_ticker(self) -> None:
        # #921 cause 2: once the old class's span ended, the new class of
        # the same company is no later class (rule 3) and holds VAL.
        resolver = self._valaris()
        for day in (date(2021, 8, 3), date(2023, 5, 1), date(2026, 10, 2)):
            assert resolver.resolve("VAL", day) == self.VALARIS_NEW, day
            assert resolver.holds(self.VALARIS_NEW, day), day
        assert resolver.report.later_class_spans == 0

    def test_the_valaris_cut_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: before the Form 25's effective day every session
        # maps as without the bar evidence.
        cut, kept = self._valaris(), self._valaris(last_bar=None)
        day = date(2019, 8, 1)
        while day < date(2020, 9, 14):
            assert cut.resolve("VAL", day) == kept.resolve("VAL", day) == self.VALARIS, day
            day += timedelta(days=1)

    def test_without_evidence_nothing_is_cut(self) -> None:
        resolver = ListingResolver([_listing("0000000002", "GONE", date(2018, 3, 1))])
        assert resolver.resolve("GONE", date(2026, 9, 30)) == "0000000002"
        assert resolver.report.ended_spans == 0


class TestBars:
    def test_raw_closes_across_the_split(self, resolver: ListingResolver) -> None:
        parsed = parse_bars(_json("daily_bars.json"), resolver.resolve)
        closes = {b.session: b.close for b in parsed.bars if b.security_id == "SEC_AAPL"}
        # AAPL split 4:1 with ex-date 2020-08-31: the source's raw closes, unadjusted.
        assert closes[date(2020, 8, 28)] == 499.23
        assert closes[date(2020, 8, 31)] == 129.04

    def test_known_at_is_the_session_close(self, resolver: ListingResolver) -> None:
        parsed = parse_bars(_json("daily_bars.json"), resolver.resolve)
        assert parsed.bars
        for bar in parsed.bars:
            assert bar.known_at == bar_known_at(bar.session)
        first = next(b for b in parsed.bars if b.security_id == "SEC_AAPL")
        assert first.session == date(2020, 8, 3)
        assert first.known_at == datetime(2020, 8, 3, 20, 0, tzinfo=UTC)

    def test_every_symbol_and_bar_is_parsed(self, resolver: ListingResolver) -> None:
        payload = _json("daily_bars.json")
        parsed = parse_bars(payload, resolver.resolve)
        assert len(parsed.bars) == sum(len(rows) for rows in payload["bars"].values())
        assert not parsed.unresolved and not parsed.placeholders

    def test_source_is_keyed_on_the_feed(self, resolver: ListingResolver) -> None:
        sip = parse_bars(_json("daily_bars.json"), resolver.resolve)
        iex = parse_bars(_json("daily_bars_iex.json"), resolver.resolve)
        assert {b.source for b in sip.bars} == {"alpaca_sip"}
        assert {b.source for b in iex.bars} == {"alpaca_iex"}

    def test_unknown_feed_raises(self) -> None:
        with pytest.raises(ValueError, match="feed"):
            feed_source({"feed": "delayed_sip", "bars": {}})
        with pytest.raises(ValueError, match="feed"):
            feed_source({"bars": {}})

    def test_unresolved_symbols_are_reported(self) -> None:
        parsed = parse_bars(_json("daily_bars.json"), ListingResolver(LISTINGS[1:]).resolve)
        assert {symbol for symbol, _ in parsed.unresolved} == {"AAPL"}
        assert all(b.security_id != "SEC_AAPL" for b in parsed.bars)

    def test_zero_volume_placeholder_is_not_a_bar(self, resolver: ListingResolver) -> None:
        payload = copy.deepcopy(_json("daily_bars.json"))
        last = payload["bars"]["KO"][-1]
        payload["bars"]["KO"].append(
            {
                **last,
                "t": "2020-10-01T04:00:00Z",
                "v": 0,
                "n": 0,
                "o": last["c"],
                "h": last["c"],
                "l": last["c"],
                "vw": last["c"],
            }
        )
        parsed = parse_bars(payload, resolver.resolve)
        assert ("SEC_KO", date(2020, 10, 1)) in parsed.placeholders
        assert all(b.session != date(2020, 10, 1) for b in parsed.bars)

    def test_half_day_known_at_early_close(self, resolver: ListingResolver) -> None:
        payload = {
            "feed": "sip",
            "bars": {
                "KO": [
                    {
                        "t": "2020-11-27T05:00:00Z",
                        "o": 50,
                        "h": 51,
                        "l": 49,
                        "c": 50.5,
                        "v": 100,
                        "n": 10,
                        "vw": 50.2,
                    }
                ]
            },
        }
        [bar] = parse_bars(payload, resolver.resolve).bars
        assert bar.session == date(2020, 11, 27)
        assert bar.known_at == datetime(2020, 11, 27, 18, 0, tzinfo=UTC)

    def test_non_session_bar_raises(self, resolver: ListingResolver) -> None:
        payload = {
            "feed": "sip",
            "bars": {
                "KO": [
                    {
                        "t": "2020-08-08T04:00:00Z",
                        "o": 50,
                        "h": 51,
                        "l": 49,
                        "c": 50.5,
                        "v": 100,
                        "n": 10,
                        "vw": 50.2,
                    }
                ]
            },
        }
        with pytest.raises(ValueError, match="session"):
            parse_bars(payload, resolver.resolve)

    def test_boolean_zeros_are_not_a_placeholder(self, resolver: ListingResolver) -> None:
        payload = {
            "feed": "sip",
            "bars": {
                "KO": [
                    {
                        "t": "2020-08-03T04:00:00Z",
                        "o": 50,
                        "h": 51,
                        "l": 49,
                        "c": 50.5,
                        "v": False,
                        "n": False,
                        "vw": 50.2,
                    }
                ]
            },
        }
        with pytest.raises(ValueError):
            parse_bars(payload, resolver.resolve)

    @pytest.mark.parametrize("trades", [False, 1.5, -1, "10"])
    def test_bad_trade_count_raises(self, resolver: ListingResolver, trades: object) -> None:
        payload = {
            "feed": "sip",
            "bars": {
                "KO": [
                    {
                        "t": "2020-08-03T04:00:00Z",
                        "o": 50,
                        "h": 51,
                        "l": 49,
                        "c": 50.5,
                        "v": 0,
                        "n": trades,
                        "vw": 50.2,
                    }
                ]
            },
        }
        with pytest.raises(ValueError, match="trade count"):
            parse_bars(payload, resolver.resolve)

    def test_repeated_bar_raises(self, resolver: ListingResolver) -> None:
        row = {
            "t": "2020-08-03T04:00:00Z",
            "o": 50,
            "h": 51,
            "l": 49,
            "c": 50.5,
            "v": 100,
            "n": 10,
            "vw": 50.2,
        }
        with pytest.raises(ValueError, match="repeats"):
            parse_bars({"feed": "sip", "bars": {"KO": [row, dict(row)]}}, resolver.resolve)

    def test_malformed_bar_raises_value_error(self, resolver: ListingResolver) -> None:
        payload = {"feed": "sip", "bars": {"KO": [{"t": "2020-08-03T04:00:00Z", "o": 50}]}}
        with pytest.raises(ValueError, match="malformed"):
            parse_bars(payload, resolver.resolve)


class TestCorporateActions:
    def test_split_on_the_first_seen_proxy(self, resolver: ListingResolver) -> None:
        parsed = parse_corporate_actions(_json("corporate_actions.json"), resolver.resolve)
        [split] = [a for a in parsed.actions if a.action_type is ActionType.SPLIT]
        assert (split.security_id, split.ex_date, split.ratio_or_amount) == (
            "SEC_AAPL",
            date(2020, 8, 31),
            4.0,
        )
        # No announcement time from Alpaca: the close of 2020-08-28.
        assert split.announced_at is None
        assert split.known_at == datetime(2020, 8, 28, 20, 0, tzinfo=UTC)
        assert split.source == "alpaca"

    def test_dividends(self, resolver: ListingResolver) -> None:
        parsed = parse_corporate_actions(_json("corporate_actions.json"), resolver.resolve)
        dividends = {
            (a.security_id, a.ex_date): a
            for a in parsed.actions
            if a.action_type is ActionType.DIVIDEND
        }
        assert set(dividends) == {
            ("SEC_AAPL", date(2020, 8, 7)),
            ("SEC_MSFT", date(2020, 8, 19)),
            ("BENCH:MTUM", date(2020, 9, 23)),
        }
        aapl = dividends[("SEC_AAPL", date(2020, 8, 7))]
        assert aapl.ratio_or_amount == 0.82
        assert aapl.known_at == action_first_seen_known_at(date(2020, 8, 7))

    def test_stock_ratio_in_cash_category_is_counted_and_not_booked(self) -> None:
        resolver = ListingResolver(
            [_listing("SCCO", "SCCO", START), _listing("PEER", "PEER", START)]
        )
        payload = {
            "cash_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 0.7, "id": "cash"},
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 1.0073, "id": "ratio"},
                {"symbol": "PEER", "ex_date": "2025-02-11", "rate": 1.0073, "id": "real"},
            ],
            "stock_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 1.0073, "id": "stock"},
            ],
        }
        parsed = parse_corporate_actions(payload, resolver.resolve)
        assert {(a.security_id, a.action_type, a.ratio_or_amount) for a in parsed.actions} == {
            ("SCCO", ActionType.DIVIDEND, 0.7),
            ("SCCO", ActionType.SPLIT, 1.0073),
            ("PEER", ActionType.DIVIDEND, 1.0073),
        }
        assert parsed.stock_ratio_cash == 1
        assert parsed.stock_dividends_stored == 1

    def test_stock_dividend_is_one_split_like_action_with_stable_identity(self) -> None:
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        payload = {
            "stock_dividends": [
                {
                    "symbol": "SCCO",
                    "ex_date": "2024-05-07",
                    "rate": 1.0104,
                    "id": "alpaca-stock-id",
                }
            ]
        }
        first = parse_corporate_actions(payload, resolver.resolve)
        second = parse_corporate_actions(payload, resolver.resolve)
        assert first == second
        assert first.stock_dividends_stored == 1
        assert len(first.actions) == 1
        [action] = first.actions
        assert action.security_id == "SCCO"
        assert action.action_type is ActionType.SPLIT
        assert action.ratio_or_amount == 1.0104
        assert action.ex_date == date(2024, 5, 7)
        assert action.known_at == action_first_seen_known_at(date(2024, 5, 7))
        assert action.source_action_id == "alpaca-stock-id"

    def test_ratio_like_cash_without_matching_stock_row_stays_cash(self) -> None:
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        payload = {
            "cash_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 1.0073},
                {"symbol": "SCCO", "ex_date": "2025-05-02", "rate": 0.7},
            ],
            "stock_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-05-02", "rate": 1.0073, "id": "stock"}
            ],
        }
        parsed = parse_corporate_actions(payload, resolver.resolve)
        assert [(a.action_type, a.ex_date, a.ratio_or_amount) for a in parsed.actions] == [
            (ActionType.DIVIDEND, date(2025, 2, 11), 1.0073),
            (ActionType.DIVIDEND, date(2025, 5, 2), 0.7),
            (ActionType.SPLIT, date(2025, 5, 2), 1.0073),
        ]
        assert parsed.stock_ratio_cash == 0

    def test_nearby_stock_rate_does_not_suppress_cash(self) -> None:
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        parsed = parse_corporate_actions(
            {
                "cash_dividends": [{"symbol": "SCCO", "ex_date": "2024-11-06", "rate": 1.0062}],
                "stock_dividends": [
                    {"symbol": "SCCO", "ex_date": "2024-11-06", "rate": 1.0063, "id": "stock"}
                ],
            },
            resolver.resolve,
        )
        assert [(a.action_type, a.ratio_or_amount) for a in parsed.actions] == [
            (ActionType.DIVIDEND, 1.0062),
            (ActionType.SPLIT, 1.0063),
        ]
        assert parsed.stock_ratio_cash == 0

    @pytest.mark.parametrize("rate", [100, 0.05, 1.0, 1.25, 1.30])
    def test_stock_rate_outside_bounds_is_refused_and_named(self, rate: float) -> None:
        # #1618: a stock dividend is 1 < rate < alpaca.stock_dividend_max_rate (1.25);
        # 0.05 would be a 20:1 reverse split, 100 a fake 100x history.
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        parsed = parse_corporate_actions(
            {
                "stock_dividends": [
                    {"symbol": "SCCO", "ex_date": "2024-05-07", "rate": rate, "id": "s"}
                ]
            },
            resolver.resolve,
        )
        assert parsed.actions == ()
        assert parsed.stock_dividends_stored == 0
        assert parsed.stock_rows_refused == (f"SCCO 2024-05-07 {float(rate)} (rate)",)

    @pytest.mark.parametrize("split_day", ["2024-12-10", "2024-12-13", "2024-12-04"])
    def test_split_paid_as_stock_dividend_adjusts_once(self, split_day: str) -> None:
        # #1618, FBYD 2024-12-10: Alpaca lists a 6-for-5 split under forward_splits
        # and as a 1.2 stock dividend; only the split is stored, the stock row is named.
        resolver = ListingResolver([_listing("FBYD", "FBYD", START)])
        parsed = parse_corporate_actions(
            {
                "forward_splits": [
                    {
                        "symbol": "FBYD",
                        "ex_date": split_day,
                        "old_rate": 5,
                        "new_rate": 6,
                        "id": "split-id",
                    }
                ],
                "stock_dividends": [
                    {"symbol": "FBYD", "ex_date": "2024-12-10", "rate": 1.2, "id": "stock-id"}
                ],
            },
            resolver.resolve,
        )
        splits = [a for a in parsed.actions if a.action_type is ActionType.SPLIT]
        assert [(a.source_action_id, a.ratio_or_amount) for a in splits] == [("split-id", 1.2)]
        assert parsed.stock_rows_refused == ("FBYD 2024-12-10 1.2 (split nearby)",)

    def test_split_beyond_the_window_does_not_refuse_the_stock_row(self) -> None:
        resolver = ListingResolver([_listing("FBYD", "FBYD", START)])
        payload = {
            "forward_splits": [
                {"symbol": "FBYD", "ex_date": "2024-12-18", "old_rate": 1, "new_rate": 2, "id": "a"}
            ],
            "stock_dividends": [
                {"symbol": "FBYD", "ex_date": "2024-12-10", "rate": 1.2, "id": "b"}
            ],
        }
        parsed = parse_corporate_actions(payload, resolver.resolve)
        assert sorted(a.source_action_id or "" for a in parsed.actions) == ["a", "b"]
        assert parsed.stock_rows_refused == ()
        narrow = AlpacaConfig(stock_dividend_split_sessions=6)
        parsed = parse_corporate_actions(payload, resolver.resolve, stock_rules=narrow)
        assert [a.source_action_id for a in parsed.actions] == ["a"]

    @pytest.mark.parametrize(
        ("rows", "named"),
        [
            # no id: identity would be (security, split, ex-date), a real split's key
            (
                [{"symbol": "SCCO", "ex_date": "2024-05-07", "rate": 1.0104}],
                ("SCCO 2024-05-07 1.0104 (no id)",),
            ),
            # two identical rows
            (
                [{"symbol": "SCCO", "ex_date": "2024-05-07", "rate": 1.0104, "id": "s"}] * 2,
                ("SCCO 2024-05-07 1.0104 (repeated id)",) * 2,
            ),
            # an id another action uses
            (
                [{"symbol": "SCCO", "ex_date": "2024-05-07", "rate": 1.0104, "id": "cash"}],
                ("SCCO 2024-05-07 1.0104 (id of another action)",),
            ),
        ],
    )
    def test_odd_stock_row_is_refused_not_a_payload_error(
        self, rows: list[dict[str, object]], named: tuple[str, ...]
    ) -> None:
        # #1618: one odd stock row must never stop the nightly ingest.
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        parsed = parse_corporate_actions(
            {
                "cash_dividends": [
                    {"symbol": "SCCO", "ex_date": "2024-05-20", "rate": 0.7, "id": "cash"}
                ],
                "stock_dividends": rows,
            },
            resolver.resolve,
        )
        assert [(a.action_type, a.ratio_or_amount) for a in parsed.actions] == [
            (ActionType.DIVIDEND, 0.7)
        ]
        assert parsed.stock_rows_refused == named

    def test_stock_and_split_without_ids_on_one_date_do_not_stop_the_parse(self) -> None:
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        parsed = parse_corporate_actions(
            {
                "forward_splits": [
                    {"symbol": "SCCO", "ex_date": "2024-05-07", "old_rate": 1, "new_rate": 2}
                ],
                "stock_dividends": [{"symbol": "SCCO", "ex_date": "2024-05-07", "rate": 1.0104}],
            },
            resolver.resolve,
        )
        assert [a.ratio_or_amount for a in parsed.actions] == [2.0]
        assert len(parsed.stock_rows_refused) == 1

    @pytest.mark.parametrize(
        ("symbol", "ex_date", "stock_rate", "cash_amount"),
        [
            ("CRESY", "2023-05-10", 1.0220393981, 1.0220394),
            ("CRESY", "2023-12-06", 1.00985, 1.0098549),
            ("IRS", "2023-12-06", 1.01748, 1.0174785),
            ("SBS", "2026-03-27", 1.00161, 1.0016098),
        ],
    )
    def test_cash_row_near_a_stock_rate_is_the_ratio_echo(
        self, symbol: str, ex_date: str, stock_rate: float, cash_amount: float
    ) -> None:
        # #1618: Alpaca's cash copy of a stock ratio differs by vendor rounding
        # (#1617's exact match keeps it); it would book a ~$1/share fake dividend.
        resolver = ListingResolver([_listing(symbol, symbol, START)])
        parsed = parse_corporate_actions(
            {
                "cash_dividends": [
                    {"symbol": symbol, "ex_date": ex_date, "rate": cash_amount, "id": "c"},
                    {"symbol": symbol, "ex_date": ex_date, "rate": 0.05, "id": "real"},
                ],
                "stock_dividends": [
                    {"symbol": symbol, "ex_date": ex_date, "rate": stock_rate, "id": "s"}
                ],
            },
            resolver.resolve,
        )
        assert sorted((a.action_type.value, a.ratio_or_amount) for a in parsed.actions) == [
            ("dividend", 0.05),
            ("split", stock_rate),
        ]
        assert parsed.stock_ratio_cash == 1

    def test_out_of_calendar_stock_row_is_counted_without_stopping_cash(self) -> None:
        resolver = ListingResolver([_listing("SCCO", "SCCO", START)])
        parsed = parse_corporate_actions(
            {
                "cash_dividends": [{"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 0.7}],
                "stock_dividends": [{"symbol": "SCCO", "ex_date": "1900-01-01", "rate": 1.0073}],
            },
            resolver.resolve,
        )
        assert [a.ratio_or_amount for a in parsed.actions] == [0.7]
        assert parsed.stock_rows_unusable == 1

    def test_source_action_id_is_alpacas_id(self, resolver: ListingResolver) -> None:
        parsed = parse_corporate_actions(_json("corporate_actions.json"), resolver.resolve)
        ids = {(a.security_id, a.ex_date): a.source_action_id for a in parsed.actions}
        assert ids[("SEC_AAPL", date(2020, 8, 7))] == "d09386ae-0c2b-4280-8aa0-295e545354b1"
        assert all(ids.values())  # every recorded action carries an id (#108)

    def test_an_action_without_an_id_has_none(self, resolver: ListingResolver) -> None:
        payload = {"cash_dividends": [{"symbol": "AAPL", "ex_date": "2020-08-07", "rate": 0.82}]}
        [action] = parse_corporate_actions(payload, resolver.resolve).actions
        assert action.source_action_id is None

    @pytest.mark.parametrize("bad", [7, "", "   "])
    def test_a_malformed_id_raises(self, resolver: ListingResolver, bad: object) -> None:
        row = {"symbol": "AAPL", "ex_date": "2020-08-07", "rate": 0.82, "id": bad}
        with pytest.raises((ValueError, TypeError)):
            parse_corporate_actions({"cash_dividends": [row]}, resolver.resolve)

    def test_reverse_split_ratio(self, resolver: ListingResolver) -> None:
        payload = {
            "reverse_splits": [
                {"symbol": "KO", "ex_date": "2020-09-14", "old_rate": 10, "new_rate": 1}
            ]
        }
        [action] = parse_corporate_actions(payload, resolver.resolve).actions
        assert (action.action_type, action.ratio_or_amount) == (ActionType.SPLIT, 0.1)

    def test_other_categories_are_reported(self, resolver: ListingResolver) -> None:
        payload = {
            **_json("corporate_actions.json"),
            "spin_offs": [],
            "name_changes": [],
            "stock_dividends": [{"symbol": "KO"}],
        }
        parsed = parse_corporate_actions(payload, resolver.resolve)
        assert parsed.unsupported == ()
        assert parsed.stock_rows_unusable == 1

    def test_resolved_on_the_session_before_ex_date(self) -> None:
        # A ticker change on the ex-date: the action belongs to the security
        # trading under the old symbol the session before.
        resolver = ListingResolver(
            [_listing("SEC_A", "OLD", START), _listing("SEC_A", "NEW", date(2020, 8, 31))]
        )
        payload = {"cash_dividends": [{"symbol": "OLD", "ex_date": "2020-08-31", "rate": 0.1}]}
        [action] = parse_corporate_actions(payload, resolver.resolve).actions
        assert action.security_id == "SEC_A"

    def test_unresolved_actions_are_reported(self) -> None:
        parsed = parse_corporate_actions(
            _json("corporate_actions.json"), ListingResolver(LISTINGS[1:]).resolve
        )
        assert {symbol for symbol, _ in parsed.unresolved} == {"AAPL"}

    @pytest.mark.parametrize(
        ("row", "match"),
        [
            ({"old_rate": 0, "new_rate": 4}, "positive"),
            ({"old_rate": 1, "new_rate": 10**400}, "malformed|finite"),
            ({"old_rate": -2, "new_rate": -1}, "positive"),
            ({"old_rate": True, "new_rate": 4}, "number"),
            ({"old_rate": "1", "new_rate": 4}, "number"),
        ],
    )
    def test_bad_split_rates_raise(
        self, resolver: ListingResolver, row: dict[str, object], match: str
    ) -> None:
        payload = {"forward_splits": [{"symbol": "AAPL", "ex_date": "2020-08-31", **row}]}
        with pytest.raises(ValueError, match=match):
            parse_corporate_actions(payload, resolver.resolve)

    @pytest.mark.parametrize("rate", [True, -0.5, float("nan"), "0.82"])
    def test_bad_dividend_rates_raise(self, resolver: ListingResolver, rate: object) -> None:
        payload = {"cash_dividends": [{"symbol": "AAPL", "ex_date": "2020-08-07", "rate": rate}]}
        with pytest.raises(ValueError):
            parse_corporate_actions(payload, resolver.resolve)

    def test_repeated_action_raises(self, resolver: ListingResolver) -> None:
        row = {"symbol": "AAPL", "ex_date": "2020-08-07", "rate": 0.82}
        with pytest.raises(ValueError, match="repeats"):
            parse_corporate_actions({"cash_dividends": [row, dict(row)]}, resolver.resolve)

    def test_category_that_is_not_a_list_raises(self, resolver: ListingResolver) -> None:
        with pytest.raises(ValueError, match="not a list"):
            parse_corporate_actions({"next_page_token": "abc"}, resolver.resolve)

    def test_malformed_action_raises_value_error(self, resolver: ListingResolver) -> None:
        with pytest.raises(ValueError, match="malformed"):
            parse_corporate_actions({"forward_splits": [{"symbol": "AAPL"}]}, resolver.resolve)


def _api_error(status: int) -> APIError:
    """An `APIError` carrying an HTTP status, as alpaca-py raises it."""
    response = requests.Response()
    response.status_code = status
    return APIError('{"message": "x"}', requests.HTTPError(response=response))


#: #3631: what the name-change and merger fetches tolerate, and what they
#: do not (a refused key, a request built wrong, a local OSError).
_TRANSIENT_ERRORS = [
    requests.ConnectionError("down"),
    requests.Timeout("slow"),
    ConnectionResetError("reset"),
    _api_error(502),
    _api_error(429),
]
_PERMANENT_ERRORS = [
    _api_error(401),
    _api_error(403),
    _api_error(422),
    PermissionError("denied"),
    FileNotFoundError("gone"),
]


def _spinoff(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "alpaca-spin-id",
        "source_symbol": "PARENT",
        "new_symbol": "CHILD",
        "ex_date": "2020-09-29",
        "process_date": "2020-10-16",
        "source_rate": 2,
        "new_rate": 1,
    }
    row.update(changes)
    return row


def _name_change(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "alpaca-name-id",
        "old_symbol": "OLD",
        "new_symbol": "NEW",
        "old_cusip": "111111111",
        "new_cusip": "222222222",
        "ex_date": "2020-09-29",
        "process_date": "2020-10-16",
    }
    row.update(changes)
    return row


class TestNewActions:
    def test_name_change_request_is_type_filtered(self, monkeypatch: pytest.MonkeyPatch) -> None:
        from alpaca.data.enums import CorporateActionsType

        from tradepartner.adapters import alpaca_raw

        requests: list[object] = []

        class Client:
            def get_corporate_actions(self, request: object) -> dict[str, object]:
                requests.append(request)
                return {"name_changes": [_name_change()]}

        monkeypatch.setattr(alpaca_raw, "_corporate_actions_client", lambda _settings: Client())
        payload = _default_fetch_name_changes(
            ["OLD"], date(2020, 10, 1), date(2020, 10, 31), settings=_settings()
        )
        assert payload == {"name_changes": [_name_change()]}
        assert len(requests) == 1
        assert requests[0].types == [CorporateActionsType.NAME_CHANGE]
        assert requests[0].limit is None

    def test_spinoff_record_and_friday_stamp(self) -> None:
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 29))]
        )
        parsed = parse_corporate_actions({"spin_offs": [_spinoff()]}, resolver.resolve)
        [action] = parsed.actions
        assert (action.security_id, action.action_type, action.ex_date) == (
            "C",
            ActionType.SPINOFF,
            date(2020, 9, 29),
        )
        assert action.ratio_or_amount == 0.5
        assert action.source_action_id == "P"
        assert action.announced_at is None
        assert action.known_at == announcement_date_known_at(date(2020, 10, 16))
        assert action.known_at == datetime(2020, 10, 19, 20, tzinfo=UTC)

    def test_spinoff_unresolved_and_self_are_reported(self) -> None:
        resolver = ListingResolver([_listing("P", "PARENT", START)])
        parsed = parse_corporate_actions({"spin_offs": [_spinoff()]}, resolver.resolve)
        assert parsed.actions == ()
        assert ("CHILD", date(2020, 9, 29)) in parsed.unresolved
        parsed = parse_corporate_actions(
            {"spin_offs": [_spinoff(source_symbol="MISSING")]}, resolver.resolve
        )
        assert ("MISSING", date(2020, 9, 29)) in parsed.unresolved
        parsed = parse_corporate_actions(
            {"spin_offs": [_spinoff(new_symbol="PARENT")]}, resolver.resolve
        )
        assert parsed.actions == ()
        assert parsed.self_spinoff == 1

    def test_a_when_issued_child_resolves_under_its_regular_way_symbol(self) -> None:
        """#2112: Alpaca names a new spin-off child by its when-issued symbol
        (`MSGR.WI`), while the master lists it as `MSGR`. The child is resolved
        under the root on its ex-date, so the row is stored, not dropped."""
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 29))]
        )
        parsed = parse_corporate_actions(
            {"spin_offs": [_spinoff(new_symbol="CHILD.WI")]}, resolver.resolve
        )
        [action] = parsed.actions
        assert (action.security_id, action.source_action_id, action.ratio_or_amount) == (
            "C",
            "P",
            0.5,
        )
        assert action.known_at == announcement_date_known_at(date(2020, 10, 16))
        assert parsed.unresolved == ()

    def test_a_when_issued_child_with_no_regular_way_listing_stays_unresolved(self) -> None:
        """#2112: no listing under the root on the ex-date (the child is not in
        the master yet, or listed only from a later session, with no first-span
        `lead`, #974) is unresolved under the symbol Alpaca gave, never stored."""
        for listings in (
            [_listing("P", "PARENT", START)],
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 30))],
        ):
            parsed = parse_corporate_actions(
                {"spin_offs": [_spinoff(new_symbol="CHILD.WI")]},
                ListingResolver(listings).resolve,
            )
            assert parsed.actions == ()
            assert ("CHILD.WI", date(2020, 9, 29)) in parsed.unresolved

    def test_only_a_trailing_when_issued_suffix_is_stripped(self) -> None:
        """#2112: `.WI` is read only as a suffix; a bare `.WI` or a `WI` inside
        the symbol resolves as written (here, to nothing)."""
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 29))]
        )
        for symbol in (".WI", "CHILD.WIX", "CHILDWI"):
            parsed = parse_corporate_actions(
                {"spin_offs": [_spinoff(new_symbol=symbol)]}, resolver.resolve
            )
            assert parsed.actions == ()
            assert (symbol, date(2020, 9, 29)) in parsed.unresolved

    @pytest.mark.parametrize(
        "field,value",
        [
            ("source_rate", 0),
            ("new_rate", -1),
            ("new_rate", float("nan")),
            ("source_rate", float("inf")),
        ],
    )
    def test_bad_spinoff_rates_raise(self, field: str, value: object) -> None:
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 29))]
        )
        with pytest.raises(ValueError):
            parse_corporate_actions({"spin_offs": [_spinoff(**{field: value})]}, resolver.resolve)

    def test_second_distribution_is_a_revision_of_the_first(self) -> None:
        # #1673 (2), spec "Spin-offs": a second distribution from the same
        # parent to the same child is a revision of the first: both records
        # come back, oldest first, each at its own stamp, so the writer's
        # revision rule picks the one known at its run.
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 1))]
        )
        first = _spinoff(id="a", ex_date="2020-09-29", process_date="2020-10-16")
        second = _spinoff(
            id="b", ex_date="2020-11-30", process_date="2020-12-04", new_rate=3, source_rate=4
        )
        for rows in ([first, second], [second, first]):
            parsed = parse_corporate_actions({"spin_offs": rows}, resolver.resolve)
            assert [
                (a.security_id, a.source_action_id, a.ex_date, a.ratio_or_amount, a.known_at)
                for a in parsed.actions
            ] == [
                ("C", "P", date(2020, 9, 29), 0.5, announcement_date_known_at(date(2020, 10, 16))),
                ("C", "P", date(2020, 11, 30), 0.75, announcement_date_known_at(date(2020, 12, 4))),
            ]
            assert parsed.spinoff_revisions == 1

    def test_repeated_identical_spinoff_row_is_one_record(self) -> None:
        resolver = ListingResolver(
            [_listing("P", "PARENT", START), _listing("C", "CHILD", date(2020, 9, 29))]
        )
        parsed = parse_corporate_actions({"spin_offs": [_spinoff(), _spinoff()]}, resolver.resolve)
        [action] = parsed.actions
        assert action.ratio_or_amount == 0.5
        assert parsed.spinoff_revisions == 0

    @pytest.mark.parametrize(
        "differing", [{"new_rate": 3}, {"ex_date": "2020-10-01"}], ids=["ratio", "ex_date"]
    )
    def test_differing_rows_on_one_process_date_are_left_out_and_named(
        self, differing: dict[str, object]
    ) -> None:
        # Two differing rows with one process date share one stamp: neither
        # is the "second" distribution, so that identity is left out and
        # named, whatever the row order, and other spin-offs are kept.
        resolver = ListingResolver(
            [
                _listing("P", "PARENT", START),
                _listing("C", "CHILD", date(2020, 9, 1)),
                _listing("D", "KIDB", date(2020, 9, 1)),
            ]
        )
        a, b, other = _spinoff(), _spinoff(**differing), _spinoff(new_symbol="KIDB")
        later = _spinoff(ex_date="2020-11-30", process_date="2020-12-04")
        for rows in ([a, b, later, other], [later, other, b, a], [b, a, a, other]):
            parsed = parse_corporate_actions({"spin_offs": rows}, resolver.resolve)
            assert [(x.security_id, x.source_action_id) for x in parsed.actions] == [("D", "P")]
            assert parsed.spinoff_unordered == ("PARENT->CHILD 2020-10-16",)

    def test_daily_actions_keep_a_revised_spinoff(self) -> None:
        # #1673 (2): two distributions in one daily payload no longer skip
        # the whole spin_offs category as malformed.
        def fetch(_symbols: list[str], _start: date, _end: date) -> dict[str, object]:
            return {
                "spin_offs": [
                    _spinoff(
                        source_symbol="AAPL",
                        new_symbol="MSFT",
                        ex_date="2020-08-03",
                        process_date="2020-08-05",
                    ),
                    _spinoff(
                        source_symbol="AAPL",
                        new_symbol="MSFT",
                        ex_date="2020-08-31",
                        process_date="2020-09-04",
                    ),
                ]
            }

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(
            ["SEC_AAPL", "SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)
        )
        assert [(a.security_id, a.ex_date) for a in actions] == [
            ("SEC_MSFT", date(2020, 8, 3)),
            ("SEC_MSFT", date(2020, 8, 31)),
        ]
        assert source.last_actions_report is not None
        assert source.last_actions_report.malformed_categories == ()
        assert "1 spin-off revision(s) in one payload" in source.resolution_summary()

    def test_spinoff_record_rejects_nonpositive_ratio(self) -> None:
        assert (
            CorporateAction(
                "C",
                ActionType("spinoff"),
                date(2020, 9, 29),
                0.5,
                announcement_date_known_at(date(2020, 10, 16)),
                "alpaca",
            ).ratio_or_amount
            == 0.5
        )
        for ratio in (0, -1, float("nan")):
            with pytest.raises(ValueError):
                CorporateAction(
                    "C",
                    ActionType("spinoff"),
                    date(2020, 9, 29),
                    ratio,
                    announcement_date_known_at(date(2020, 10, 16)),
                    "alpaca",
                )

    def test_name_change_candidates_reuse_conflict_and_unresolved(self) -> None:
        process = date(2020, 10, 16)
        plain = ListingResolver([_listing("A", "OLD", START), _listing("A", "NEW", process)])
        [change] = parse_corporate_actions(
            {"name_changes": [_name_change()]}, plain.resolve
        ).symbol_changes
        assert (change.security_id, change.old_symbol, change.new_symbol) == ("A", "OLD", "NEW")
        assert (change.old_cusip, change.new_cusip, change.source_action_id) == (
            "111111111",
            "222222222",
            "alpaca-name-id",
        )
        assert change.known_at == announcement_date_known_at(process)
        renamed_with_reuse = ListingResolver(
            [
                _listing("A", "OLD", START),
                _listing("A", "NEW", process),
                _listing("B", "OLD", date(2020, 10, 15)),
            ]
        )
        assert (
            parse_corporate_actions({"name_changes": [_name_change()]}, renamed_with_reuse.resolve)
            .symbol_changes[0]
            .security_id
            == "A"
        )
        fallback = ListingResolver([_listing("A", "OLD", START)])
        assert (
            parse_corporate_actions({"name_changes": [_name_change()]}, fallback.resolve)
            .symbol_changes[0]
            .security_id
            == "A"
        )
        reused = ListingResolver(
            [_listing("A", "OLD", START), _listing("B", "OLD", date(2020, 10, 15))]
        )
        parsed = parse_corporate_actions({"name_changes": [_name_change()]}, reused.resolve)
        assert parsed.symbol_changes[0].security_id == "A"
        assert parsed.symbol_change_reused == 1
        assert parsed.reused_symbols == ("OLD->NEW: A",)
        conflict = ListingResolver([_listing("A", "OLD", START), _listing("B", "NEW", process)])
        parsed = parse_corporate_actions({"name_changes": [_name_change()]}, conflict.resolve)
        assert parsed.symbol_changes == ()
        assert parsed.symbol_change_conflict == 1
        parsed = parse_corporate_actions(
            {"name_changes": [_name_change()]},
            ListingResolver([_listing("B", "NEW", process)]).resolve,
        )
        assert parsed.symbol_changes == ()
        assert parsed.unresolved


def _row(day: date, close: float) -> dict[str, object]:
    return {
        "t": f"{day.isoformat()}T04:00:00Z",
        "o": close,
        "h": close,
        "l": close,
        "c": close,
        "v": 1_000_000,
        "n": 10_000,
        "vw": close,
    }


class TestRenameLead:
    """#843 (owner decision (d) -> (b)): a renamed company's new ticker also
    resolves to it, inside the old ticker's span, on the sessions where the
    company has no bar under its own symbols in the same payload, so the
    hole between the old symbol's last bar and the cover page that shows
    the new ticker closes. Alpaca copies a renamed company's history onto
    the new symbol (#104 research: META's pre-rename bars equal FB's)."""

    FB = "0001326801"
    CHANGE = date(2022, 6, 9)  # META's first session
    COVER = date(2022, 7, 27)  # the first cover page naming META
    FB_DAYS: ClassVar[list[date]] = [date(2022, 6, 6), date(2022, 6, 7), date(2022, 6, 8)]
    META_DAYS: ClassVar[list[date]] = [
        *FB_DAYS,
        date(2022, 6, 9),
        date(2022, 6, 10),
        date(2022, 7, 26),
        date(2022, 7, 27),
    ]

    def _listings(self) -> list[dict[str, object]]:
        return [
            _listing(self.FB, "FB", START, "Class A Common Stock"),
            _listing(self.FB, "META", self.COVER, "Class A Common Stock"),
        ]

    def _payload(self, **extra: list[dict[str, object]]) -> dict[str, Any]:
        return {
            "feed": "sip",
            "bars": {
                "FB": [_row(d, 190.0 + i) for i, d in enumerate(self.FB_DAYS)],
                # Alpaca's META history repeats FB's closes before the change.
                "META": [_row(d, 190.0 + i) for i, d in enumerate(self.META_DAYS)],
                **extra,
            },
        }

    def test_the_new_symbol_closes_the_hole_from_the_old_symbols_last_bar(self) -> None:
        resolver = ListingResolver(self._listings(), rename_lead_days=400)
        parsed = parse_bars(self._payload(), resolver.resolve, resolver.lead)
        sessions = [b.session for b in parsed.bars if b.security_id == self.FB]
        assert sessions == self.META_DAYS  # each once: FB's three, then META's
        assert [b.close for b in parsed.bars][:3] == [190.0, 191.0, 192.0]
        assert set(parsed.unresolved) == {("META", d) for d in self.FB_DAYS}
        for bar in parsed.bars:
            assert bar.known_at == bar_known_at(bar.session)  # no record stamped early

    def test_without_a_lead_window_the_hole_stays(self) -> None:
        resolver = ListingResolver(self._listings())
        parsed = parse_bars(self._payload(), resolver.resolve, resolver.lead)
        assert [b.session for b in parsed.bars] == [*self.FB_DAYS, date(2022, 7, 27)]

    def test_the_lead_never_changes_what_resolve_says(self) -> None:
        # No look-ahead in the key mapping: the lead only fills sessions the
        # security has no bar on, and `resolve` is the same with or without it.
        sessions = [date(2022, m, d) for m in (5, 6, 7, 8) for d in (2, 9, 15, 27)]
        with_lead = ListingResolver(self._listings(), rename_lead_days=400)
        without = ListingResolver(self._listings())
        for ticker in ("FB", "META"):
            for session in sessions:
                assert with_lead.resolve(ticker, session) == without.resolve(ticker, session)

    def test_the_window_is_bounded_by_config(self) -> None:
        resolver = ListingResolver(self._listings(), rename_lead_days=30)
        assert resolver.lead("META", date(2022, 6, 27)) == self.FB
        assert resolver.lead("META", date(2022, 6, 24)) is None  # 33 days before
        assert resolver.lead("META", self.COVER) is None  # META's own span from here

    def test_the_lead_is_fetched_held_and_kept_by_the_repair(self) -> None:
        resolver = ListingResolver(self._listings(), rename_lead_days=400)
        assert resolver.symbols(self.FB, date(2022, 6, 1), date(2022, 6, 30)) == ["FB", "META"]
        assert resolver.symbols(self.FB, date(2020, 6, 1), date(2020, 6, 30)) == ["FB"]
        assert resolver.holds(self.FB, date(2022, 6, 10))  # repair-resolution keeps it

    def test_a_contested_holder_of_the_new_ticker_never_blocks_the_lead(self) -> None:
        # Roundhill's META ETF (a span the rename contests) resolves to
        # nothing; Alpaca's META history there is Facebook's.
        resolver = ListingResolver(
            [*self._listings(), _listing("SEC_ROUNDHILL", "META", date(2021, 6, 30))],
            rename_lead_days=400,
        )
        assert resolver.lead("META", date(2022, 6, 10)) == self.FB
        assert resolver.lead("META", date(2021, 9, 1)) == self.FB  # FB has bars: never used

    def test_an_old_ticker_reused_at_once_takes_no_lead(self) -> None:
        # PROG -> PRG while the new Aaron's lists AAN the same day: AAN's
        # rows resolve to Aaron's, and the lead steps aside (#869's case;
        # code-review on #893: a stale AAN bar on PROG must stay repairable).
        prog, aarons = "0001808834", "0001821393"
        resolver = ListingResolver(
            [
                _listing(prog, "AAN", START, "Common Stock"),
                _listing(prog, "PRG", date(2021, 2, 25), "Common Stock"),
                _listing(aarons, "AAN", date(2020, 12, 1), "Common Stock"),
            ],
            rename_lead_days=400,
        )
        day = date(2020, 12, 2)
        payload = {"feed": "sip", "bars": {"AAN": [_row(day, 18.41)], "PRG": [_row(day, 48.0)]}}
        parsed = parse_bars(payload, resolver.resolve, resolver.lead)
        assert {(b.security_id, b.close) for b in parsed.bars} == {(aarons, 18.41)}
        assert not resolver.holds(prog, day)
        assert resolver.lead("PRG", date(2020, 11, 30)) == prog  # before the reuse

    def test_a_placeholder_under_the_old_symbol_stops_the_lead(self) -> None:
        resolver = ListingResolver(self._listings(), rename_lead_days=400)
        day = date(2022, 6, 9)
        placeholder = {**_row(day, 192.0), "v": 0, "n": 0}
        payload = self._payload()
        payload["bars"]["FB"].append(placeholder)
        parsed = parse_bars(payload, resolver.resolve, resolver.lead)
        assert day not in [b.session for b in parsed.bars]
        assert (self.FB, day) in parsed.placeholders
        assert ("META", day) in parsed.unresolved

    def test_the_repair_judges_actions_without_the_lead(self) -> None:
        # quant-auditor and code-review on #893: actions take no lead. Here
        # OLD is contested (another company renames into it later), so only
        # the lead holds the renamed company's gap sessions.
        from tradepartner.repair import misattributed

        sid, other = "0000000003", "0000000004"
        resolver = ListingResolver(
            [
                _listing(sid, "OLD", START, "Common Stock"),
                _listing(sid, "NEWT", date(2022, 7, 1), "Common Stock"),
                _listing(other, "XO", START, "Common Stock"),
                _listing(other, "OLD", date(2022, 6, 20), "Common Stock"),  # live: #1696
            ],
            rename_lead_days=400,
        )
        day = date(2022, 6, 15)
        assert resolver.holds(sid, day)
        assert not resolver.holds(sid, day, actions=True)
        found = misattributed(resolver, [(sid, day, 1)], [(sid, date(2022, 6, 16), 1)])
        assert dict(found.bars) == {}
        assert dict(found.actions) == {(sid, date(2022, 6, 16)): 1}

    def test_a_span_ended_at_its_own_delisting_has_no_lead(self) -> None:
        sid = "0000000002"
        resolver = ListingResolver(
            [
                _listing(sid, "OLD", date(2018, 3, 1), "Common Stock"),
                _listing(sid, "NEWT", date(2022, 3, 1), "Common Stock"),
            ],
            _evidence(
                [],
                [_ended(sid, "OLD", "Common Stock", date(2021, 6, 1), valid_from=date(2018, 3, 1))],
            ),
            rename_lead_days=400,
        )
        assert resolver.lead("NEWT", date(2021, 9, 1)) is None

    def test_the_price_source_asks_for_both_symbols_and_fills(self) -> None:
        calls: list[tuple[list[str], bool]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append((symbols, asof is not None))
            return self._payload()

        source = AlpacaPriceSource(
            ListingResolver(self._listings(), rename_lead_days=400),
            fetch_bars=fetch,
            settings=_settings(),
        )
        bars = source.bars([self.FB], date(2022, 6, 1), date(2022, 6, 30))
        # #1314: FB's span has ended, so FB is asked with asof inside it.
        assert calls == [(["FB"], True), (["META"], False)]
        assert [b.session for b in bars] == [d for d in self.META_DAYS if d.month == 6]


class TestFirstSpanLead:
    """#974 (owner decision 2026-10-05, option (a)): a security's first
    assigned equity span also leads back to the security's first session,
    under the span's ticker. A META-shaped case: Facebook's first
    ticker-bearing cover page (`FB`) is from 2019-07-24, its first filing
    from 2012, and Alpaca serves `FB` bars from 2016 on."""

    META = "0001326801"
    FIRST = date(2012, 5, 18)  # the first session of the earliest securities row
    COVER = date(2019, 7, 24)  # the first cover page naming FB
    DAYS: ClassVar[list[date]] = [
        date(2016, 6, 1),
        date(2017, 5, 31),
        date(2017, 6, 1),
        date(2018, 7, 2),
        date(2019, 7, 23),
        date(2019, 7, 24),
        date(2019, 7, 25),
    ]
    OTHER = "0000000099"

    def _listings(self, *extra: dict[str, object]) -> list[dict[str, object]]:
        return [_listing(self.META, "FB", self.COVER, "Class A Common Stock"), *extra]

    def _resolver(
        self, *extra: dict[str, object], first: date | None = FIRST, **kwargs: Any
    ) -> ListingResolver:
        sessions = None if first is None else {self.META: first}
        return ListingResolver(self._listings(*extra), first_sessions=sessions, **kwargs)

    def _payload(self) -> dict[str, Any]:
        return {
            "feed": "sip",
            "bars": {"FB": [_row(d, 150.0 + i) for i, d in enumerate(self.DAYS)]},
        }

    def _split(self, symbol: str, ex_date: date) -> dict[str, Any]:
        row = {"symbol": symbol, "ex_date": ex_date.isoformat(), "new_rate": 2, "old_rate": 1}
        return {"forward_splits": [row | {"id": f"split-{symbol}-{ex_date}"}]}

    def test_bars_before_the_first_cover_page_are_assigned(self) -> None:
        resolver = self._resolver()
        parsed = parse_bars(self._payload(), resolver.resolve, resolver.lead)
        assert [(b.security_id, b.session) for b in parsed.bars] == [
            (self.META, d) for d in self.DAYS
        ]
        assert parsed.unresolved == ()
        for bar in parsed.bars:
            assert bar.known_at == bar_known_at(bar.session)  # no record stamped early
        # From the span's start its own rows win: the lead stops there.
        assert resolver.lead("FB", self.COVER) is None
        assert resolver.resolve("FB", self.COVER) == self.META
        assert resolver.report.first_span_leads == 1
        assert resolver.report.first_span_refused == 0
        assert "1 securities led by a first-span lead" in resolver.report.summary()

    def test_the_lead_never_changes_what_resolve_says(self) -> None:
        # No look-ahead in the key mapping: the lead only fills sessions no
        # span resolves, and `resolve` is the same with or without it.
        listings = (
            _listing(self.OTHER, "XO", date(2015, 1, 2), "Common Stock"),
            _listing(self.OTHER, "XOX", date(2018, 3, 1), "Common Stock"),
        )
        with_lead = self._resolver(*listings)
        without = self._resolver(*listings, first=None)
        assert with_lead.report.first_span_leads == 1
        sessions = [date(y, m, 3) for y in range(2011, 2023) for m in (1, 4, 7, 10)]
        sessions += [self.FIRST, self.COVER, *self.DAYS]
        for ticker in ("FB", "XO", "XOX"):
            for session in sessions:
                assert with_lead.resolve(ticker, session) == without.resolve(ticker, session)

    def test_no_lead_before_the_first_session(self) -> None:
        resolver = self._resolver()
        assert resolver.lead("FB", date(2012, 5, 17)) is None
        assert resolver.lead("FB", self.FIRST) == self.META
        assert not resolver.holds(self.META, date(2012, 5, 17))
        assert resolver.holds(self.META, self.FIRST)

    def test_a_first_span_starting_on_the_first_session_has_no_lead(self) -> None:
        resolver = self._resolver(first=self.COVER)
        assert resolver.lead("FB", date(2019, 7, 23)) is None
        assert resolver.report.first_span_leads == 0

    def test_a_reused_ticker_refuses_the_whole_lead(self) -> None:
        # Another security's assigned FB span covering 2017: a reuse the
        # master knows of. No lead on any session, not only the reuse's.
        resolver = self._resolver(
            _listing(self.OTHER, "FB", date(2016, 6, 1), "Common Stock"),
            _listing(self.OTHER, "OTHR", date(2017, 9, 1), "Common Stock"),
        )
        for session in (self.FIRST, date(2014, 1, 2), date(2017, 6, 1), date(2019, 7, 23)):
            assert resolver.lead("FB", session) is None
            assert not resolver.holds(self.META, session)
        assert resolver.symbols(self.META, date(2013, 1, 2), date(2015, 12, 31)) == []
        assert resolver.report.first_span_leads == 0
        assert resolver.report.first_span_refused == 1
        assert "1 refused one for a reused ticker" in resolver.report.summary()
        payload = self._payload()
        parsed = parse_bars(payload, resolver.resolve, resolver.lead)
        assert all(b.session >= self.COVER for b in parsed.bars if b.security_id == self.META)

    def test_a_non_equity_span_of_the_ticker_in_the_window_refuses(self) -> None:
        resolver = self._resolver(_listing(self.OTHER, "FB", date(2017, 3, 1), "Senior Notes"))
        assert resolver.lead("FB", date(2014, 1, 2)) is None
        assert resolver.report.first_span_refused == 1

    def test_a_placeholder_span_of_the_ticker_never_refuses(self) -> None:
        # Another security's rows under a placeholder never name FB.
        resolver = self._resolver(_listing(self.OTHER, "N/A", date(2017, 3, 1), "Common Stock"))
        assert resolver.lead("FB", date(2017, 6, 1)) == self.META
        assert resolver.report.first_span_refused == 0

    def test_another_securitys_span_outside_the_window_never_refuses(self) -> None:
        resolver = self._resolver(
            _listing(self.OTHER, "FB", date(2008, 1, 2), "Common Stock"),
            _listing(self.OTHER, "OTHR", date(2011, 1, 3), "Common Stock"),
        )
        assert resolver.lead("FB", date(2017, 6, 1)) == self.META
        assert resolver.report.first_span_refused == 0

    def test_a_contested_first_span_takes_no_lead(self) -> None:
        # Another security renames into FB later: META's span is contested.
        resolver = self._resolver(
            _listing(self.OTHER, "XO", date(2015, 1, 2), "Common Stock"),
            _listing(self.OTHER, "FB", date(2021, 3, 1), "Common Stock"),
        )
        assert resolver.lead("FB", date(2017, 6, 1)) is None
        assert resolver.report.first_span_leads == 0
        assert resolver.report.first_span_refused == 0

    def test_a_tied_first_span_takes_no_lead(self) -> None:
        # code-review on #983: two securities' FB spans start the same day
        # (rule 4): `resolve` gives FB to no one, so neither gets a lead.
        resolver = ListingResolver(
            [*self._listings(), _listing(self.OTHER, "FB", self.COVER, "Common Stock")],
            first_sessions={self.META: self.FIRST, self.OTHER: date(2018, 1, 2)},
        )
        assert resolver.resolve("FB", self.COVER) is None
        for session in (date(2014, 1, 2), date(2018, 6, 1)):
            assert resolver.lead("FB", session) is None
        assert resolver.report.first_span_leads == 0

    def test_an_earlier_non_equity_span_of_the_security_takes_no_lead(self) -> None:
        resolver = self._resolver(_listing(self.META, "FBN", date(2018, 1, 2), "Notes due 2025"))
        assert resolver.lead("FB", date(2017, 6, 1)) is None
        assert resolver.report.first_span_leads == 0

    def test_an_earlier_placeholder_span_of_the_security_is_skipped(self) -> None:
        resolver = self._resolver(_listing(self.META, "N/A", date(2018, 1, 2), "Common Stock"))
        assert resolver.lead("FB", date(2017, 6, 1)) == self.META
        assert resolver.lead("FB", date(2018, 6, 1)) == self.META
        assert resolver.report.first_span_leads == 1

    def test_symbols_cover_the_lead_window(self) -> None:
        resolver = self._resolver()
        assert resolver.symbols(self.META, date(2017, 1, 3), date(2017, 12, 29)) == ["FB"]
        assert resolver.symbols(self.META, date(2011, 1, 3), date(2011, 12, 30)) == []

    def test_holds_a_bar_and_an_action_in_the_window(self) -> None:
        resolver = self._resolver()
        day = date(2017, 5, 31)
        assert resolver.holds(self.META, day)
        assert resolver.holds(self.META, day, actions=True)

    def test_actions_never_take_the_rename_lead(self) -> None:
        # TestRenameLead's contested OLD: only the rename lead holds the gap.
        sid, other = "0000000003", "0000000004"
        resolver = ListingResolver(
            [
                _listing(sid, "OLD", START, "Common Stock"),
                _listing(sid, "NEWT", date(2022, 7, 1), "Common Stock"),
                _listing(other, "XO", START, "Common Stock"),
                _listing(other, "OLD", date(2022, 6, 20), "Common Stock"),  # live: #1696
            ],
            rename_lead_days=400,
            first_sessions={sid: self.FIRST, other: self.FIRST},
        )
        day = date(2022, 6, 15)  # inside OLD -> NEWT's #843 rename gap
        assert resolver.holds(sid, day)
        assert not resolver.holds(sid, day, actions=True)
        assert resolver.lead("NEWT", day) == sid
        assert resolver.lead("NEWT", day, actions=True) is None
        assert not resolver.holds(sid, date(2014, 6, 2))  # OLD is contested: no first-span lead

    def test_a_split_in_the_window_is_parsed_to_the_security(self) -> None:
        resolver = self._resolver()
        ex_date = date(2017, 6, 1)
        parsed = parse_corporate_actions(
            self._split("FB", ex_date), resolver.resolve, partial(resolver.lead, actions=True)
        )
        [split] = parsed.actions
        assert (split.security_id, split.ex_date, split.ratio_or_amount) == (
            self.META,
            ex_date,
            2.0,
        )
        assert split.known_at == action_first_seen_known_at(ex_date)
        without = parse_corporate_actions(self._split("FB", ex_date), resolver.resolve)
        assert without.actions == ()
        assert without.unresolved == (("FB", ex_date),)

    def test_a_split_in_a_rename_gap_is_still_not_parsed(self) -> None:
        resolver = ListingResolver(TestRenameLead()._listings(), rename_lead_days=400)
        ex_date = date(2022, 6, 15)
        parsed = parse_corporate_actions(
            self._split("META", ex_date), resolver.resolve, partial(resolver.lead, actions=True)
        )
        assert parsed.actions == ()
        assert parsed.unresolved == (("META", ex_date),)

    def test_the_price_source_asks_for_the_led_symbol_and_keeps_bars_and_split(self) -> None:
        calls: list[tuple[str, list[str]]] = []

        def fetch_bars(symbols: list[str], start: date, end: date) -> dict[str, Any]:
            calls.append(("bars", symbols))
            return self._payload()

        def fetch_actions(symbols: list[str], start: date, end: date) -> dict[str, Any]:
            calls.append(("actions", symbols))
            return self._split("FB", date(2017, 6, 1))

        source = AlpacaPriceSource(
            self._resolver(),
            fetch_bars=fetch_bars,
            fetch_actions=fetch_actions,
            settings=_settings(),
        )
        start, end = date(2017, 1, 3), date(2017, 12, 29)
        bars = source.bars([self.META], start, end)
        actions = source.corporate_actions([self.META], start, end)
        assert calls == [("bars", ["FB"]), ("actions", ["FB"])]
        assert [b.session for b in bars] == [date(2017, 5, 31), date(2017, 6, 1)]
        assert [(a.security_id, a.ex_date) for a in actions] == [(self.META, date(2017, 6, 1))]
        assert "1 securities led by a first-span lead" in source.resolution_summary()

    def test_without_first_sessions_nothing_changes(self) -> None:
        resolver = self._resolver(first=None)
        parsed = parse_bars(self._payload(), resolver.resolve, resolver.lead)
        assert [b.session for b in parsed.bars] == [d for d in self.DAYS if d >= self.COVER]
        assert resolver.lead("FB", date(2017, 6, 1)) is None
        assert not resolver.holds(self.META, date(2017, 6, 1))
        assert resolver.symbols(self.META, date(2017, 1, 3), date(2017, 12, 29)) == []
        assert resolver.report.first_span_leads == 0
        assert resolver.report.first_span_refused == 0


class TestClassFirstSpanLead:
    """#3080 (#3053 item 8): a class id (`<cik>:<class>`) gets its own
    `securities` row only when a cover page first names its class, so its
    first session is its first span's start and the #974 lead had an empty
    window. A class that is its company's only equity id leads from its
    company's first session. A BLNK-shaped case: Blink Charging's bare CIK
    files from 2008, lists on NASDAQ 2018-02-14, and its first cover page
    (2021-08-13) names `BLNK` (Common Stock, the class id) and `BLNKW`
    (warrants, the bare id)."""

    CIK = "0001429764"
    CLASS = "0001429764:common-stock"
    COMPANY_FIRST = date(2008, 3, 18)
    COVER = date(2021, 8, 13)
    DAYS: ClassVar[list[date]] = [
        date(2018, 6, 1),
        date(2019, 6, 3),
        date(2021, 8, 12),
        date(2021, 8, 13),
        date(2021, 8, 16),
    ]
    OTHER = "0000000099"

    def _listings(self, *extra: dict[str, object]) -> list[dict[str, object]]:
        return [
            _listing(self.CIK, "BLNKW", self.COVER, "Common Stock Purchase Warrants"),
            _listing(self.CLASS, "BLNK", self.COVER, "Common Stock"),
            *extra,
        ]

    def _sessions(self, **extra: date) -> dict[str, date]:
        return {self.CIK: self.COMPANY_FIRST, self.CLASS: self.COVER, **extra}

    def _resolver(
        self, *extra: dict[str, object], sessions: Mapping[str, date] | None = None
    ) -> ListingResolver:
        return ListingResolver(
            self._listings(*extra),
            first_sessions=self._sessions() if sessions is None else sessions,
        )

    def _payload(self) -> dict[str, Any]:
        return {
            "feed": "sip",
            "bars": {"BLNK": [_row(d, 10.0 + i) for i, d in enumerate(self.DAYS)]},
        }

    def test_the_only_equity_class_leads_from_its_companys_first_session(self) -> None:
        resolver = self._resolver()
        lead = resolver.first_span_lead(self.CLASS)
        assert lead is not None
        assert (lead.ticker, lead.start, lead.end) == ("BLNK", self.COMPANY_FIRST, self.COVER)
        parsed = parse_bars(self._payload(), resolver.resolve, resolver.lead)
        assert [(b.security_id, b.session) for b in parsed.bars] == [
            (self.CLASS, d) for d in self.DAYS
        ]
        for bar in parsed.bars:
            assert bar.known_at == bar_known_at(bar.session)  # no record stamped early
        assert resolver.report.first_span_leads == 1
        # The warrants' bare id holds no equity span: it leads nothing.
        assert resolver.first_span_lead(self.CIK) is None

    def test_no_lead_before_the_companys_first_session(self) -> None:
        resolver = self._resolver()
        assert resolver.lead("BLNK", date(2008, 3, 17)) is None
        assert resolver.lead("BLNK", self.COMPANY_FIRST) == self.CLASS

    def test_a_company_row_unknown_at_the_run_gives_no_lead(self) -> None:
        # No look-ahead: `first_sessions` holds only the rows known at the
        # run (`repair.first_sessions`); without the company's row the class
        # keeps its own first session, which equals its span start.
        resolver = self._resolver(sessions={self.CLASS: self.COVER})
        assert resolver.first_span_lead(self.CLASS) is None
        assert resolver.lead("BLNK", date(2019, 6, 3)) is None

    def test_a_class_with_no_own_first_session_gets_no_lead(self) -> None:
        # quant-auditor on #3090: its `securities` rows retracted or unknown
        # at the run while its listings still stand: no lead, as before.
        resolver = self._resolver(sessions={self.CIK: self.COMPANY_FIRST})
        assert resolver.first_span_lead(self.CLASS) is None
        assert resolver.lead("BLNK", date(2019, 6, 3)) is None

    def test_an_own_earlier_first_session_still_wins(self) -> None:
        own = date(2005, 1, 3)
        resolver = self._resolver(sessions=self._sessions(**{self.CLASS: own}))
        lead = resolver.first_span_lead(self.CLASS)
        assert lead is not None and lead.start == own

    def test_the_lead_never_changes_what_resolve_says(self) -> None:
        with_lead = self._resolver()
        without = self._resolver(sessions={self.CLASS: self.COVER})
        sessions = [date(y, m, 3) for y in range(2007, 2023) for m in (1, 4, 7, 10)]
        for ticker in ("BLNK", "BLNKW"):
            for session in [*sessions, *self.DAYS]:
                assert with_lead.resolve(ticker, session) == without.resolve(ticker, session)

    def test_a_company_with_another_equity_id_gets_no_company_lead(self) -> None:
        # The bare id traded under an earlier ticker (a rename across two
        # ids of one company): leading the class id back would copy the
        # renamed history onto a second id. Fail closed: own rule only.
        resolver = self._resolver(_listing(self.CIK, "CCGI", date(2019, 8, 1), "Common Stock"))
        assert resolver.first_span_lead(self.CLASS) is None
        assert resolver.lead("BLNK", date(2019, 6, 3)) is None

    def test_a_sibling_class_blocks_the_company_lead(self) -> None:
        sibling = f"{self.CIK}:class-b-common-stock"
        resolver = self._resolver(_listing(sibling, "BLNKB", self.COVER, "Class B Common Stock"))
        assert resolver.first_span_lead(self.CLASS) is None

    def test_a_repair_successor_of_the_company_blocks_the_company_lead(self) -> None:
        successor = f"{self.CIK}@2023-01-03"
        resolver = self._resolver(_listing(successor, "BLNK2", date(2023, 1, 3), "Common Stock"))
        assert resolver.first_span_lead(self.CLASS) is None

    def test_another_companys_unrelated_id_never_blocks(self) -> None:
        resolver = self._resolver(_listing(self.OTHER, "OTHR", date(2015, 1, 2), "Common Stock"))
        lead = resolver.first_span_lead(self.CLASS)
        assert lead is not None and lead.start == self.COMPANY_FIRST

    def test_a_reused_ticker_still_refuses_the_whole_lead(self) -> None:
        resolver = self._resolver(
            _listing(self.OTHER, "BLNK", date(2012, 1, 3), "Common Stock"),
            _listing(self.OTHER, "OTHR", date(2014, 1, 2), "Common Stock"),
        )
        assert resolver.first_span_lead(self.CLASS) is None
        assert resolver.report.first_span_refused == 1


class TestSuccessorDuplicate:
    """#874: a repair successor (`<cik>@<date>`, #826) whose row duplicates
    its predecessor's (same ticker, same `valid_from`) holds the ticker;
    the pair is not ambiguous, so the ticker never resolves to nobody."""

    OLD_MATCH, IAC, SUCC = "0001575189", "0000891103", "0000891103@2020-08-10"

    def _match(self) -> list[dict[str, object]]:
        day = date(2020, 8, 10)
        return [
            _listing(self.OLD_MATCH, "MTCH", date(2019, 3, 1), "Common Stock"),
            _listing(self.IAC, "IAC", START, "Common Stock"),
            _listing(self.IAC, "MTCH", day, "Common Stock"),
            _listing(self.SUCC, "MTCH", day, "Common Stock"),
        ]

    def test_the_successor_holds_the_duplicated_ticker(self) -> None:
        resolver = ListingResolver(self._match())
        for session in (date(2020, 8, 12), date(2022, 9, 1), date(2026, 9, 1)):
            assert resolver.resolve("MTCH", session) == self.SUCC, session
            assert resolver.holds(self.SUCC, session)
            assert not resolver.holds(self.IAC, session)
        assert resolver.resolve("IAC", date(2020, 3, 2)) == self.IAC
        assert resolver.report.ambiguous_spans == 0
        assert resolver.report.successor_duplicates == 1
        assert "1 predecessor rows duplicated by a successor" in resolver.report.summary()
        assert resolver.symbols(self.SUCC, date(2020, 8, 3), date(2020, 8, 31)) == ["MTCH"]
        assert resolver.symbols(self.IAC, date(2020, 8, 3), date(2020, 8, 31)) == ["IAC"]

    def test_the_successor_id_may_carry_another_day(self) -> None:
        # CHRD: 0001486159@2021-03-08 duplicates the 2022-08-04 CHRD row.
        day = date(2022, 8, 4)
        resolver = ListingResolver(
            [
                _listing("0001486159", "OAS", START, "Common Stock"),
                _listing("0001486159", "CHRD", day, "Common Stock"),
                _listing("0001486159@2021-03-08", "OAS", date(2021, 3, 8), "Common Stock"),
                _listing("0001486159@2021-03-08", "CHRD", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("CHRD", date(2024, 1, 2)) == "0001486159@2021-03-08"

    def test_a_class_predecessor_is_succeeded_too(self) -> None:
        day = date(2021, 8, 5)
        resolver = ListingResolver(
            [
                _listing("0000020520:common-stock", "FYBR", day, "Common Stock"),
                _listing("0000020520@2021-08-05-2", "FYBR", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("FYBR", date(2022, 1, 3)) == "0000020520@2021-08-05-2"

    @pytest.mark.parametrize("second", [False, True])
    def test_a_successor_of_a_successor_holds_the_ticker(self, second: bool) -> None:
        # code-review on #886: a second relisting succeeds the first successor.
        day = date(2022, 1, 3)
        newer = "0000000001@2021-06-01-2" if second else "0000000001@2022-01-03"
        older = "0000000001@2021-06-01" if second else "0000000001@2018-01-02"
        resolver = ListingResolver(
            [
                _listing(older, "CCC", day, "Common Stock"),
                _listing(newer, "CCC", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("CCC", date(2023, 1, 3)) == newer
        assert resolver.report.successor_duplicates == 1

    @pytest.mark.parametrize("order", [1, -1])
    def test_a_disputed_predecessor_never_outwaits_its_successor(self, order: int) -> None:
        # quant-auditor and code-review on #886: both rows claim a live
        # holder's ticker; once the holder moves on, the successor holds it.
        holder, pred, succ = "0000000009", "0000000005", "0000000005@2020-08-10"
        day, moved = date(2020, 8, 10), date(2021, 3, 1)
        rows = [
            _listing(holder, "XX", date(2010, 1, 4), "Common Stock"),
            _listing(holder, "YY", moved, "Common Stock"),
            _listing(pred, "PP", date(2010, 1, 4), "Common Stock"),
            *[_listing(sid, "XX", day, "Common Stock") for sid in (pred, succ)[::order]],
        ]
        facts = [
            _shares(holder, date(2022, 6, 30), 100.0, date(2022, 8, 1)),
            _shares(pred, date(2022, 6, 30), 50.0, date(2022, 8, 1)),
        ]
        resolver = ListingResolver(rows, _evidence(facts))
        assert resolver.resolve("XX", date(2020, 9, 1)) is None  # the holder's wait
        assert resolver.resolve("XX", date(2022, 1, 3)) == succ
        assert resolver.report.successor_duplicates == 1

    @pytest.mark.parametrize(
        "other",
        [
            "0000000002@2021-08-05",
            "0000020520:x@2021-08-05",
            "0000020520@21-08-05",
            "0000020520@2021-08-05x",
        ],
    )
    def test_anything_else_on_the_same_day_stays_ambiguous(self, other: str) -> None:
        day = date(2021, 8, 5)
        resolver = ListingResolver(
            [
                _listing("0000020520", "FYBR", day, "Common Stock"),
                _listing(other, "FYBR", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("FYBR", date(2022, 1, 3)) is None
        assert resolver.report.ambiguous_spans == 2
        assert resolver.report.successor_duplicates == 0

    def test_the_successor_rule_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: the successor and the duplicate land on one day, and
        # every session before it keeps its mapping (old Match Group's own
        # MTCH left out: IAC's rename into MTCH contests it, the documented
        # exception).
        rows = self._match()[1:]
        cut = date(2020, 8, 10)
        full = ListingResolver(rows)
        early = ListingResolver([r for r in rows if r["valid_from"] < cut])  # type: ignore[operator]
        sessions = [date(y, m, 1) for y in range(2016, 2021) for m in range(1, 13)]
        for ticker in ("MTCH", "IAC"):
            for session in (s for s in sessions if s < cut):
                assert full.resolve(ticker, session) == early.resolve(ticker, session)


class TestUnreadableTickers:
    """#844: a cover page that puts junk in the trading-symbol field (an
    exchange name, a footnote marker) never ends the company's span."""

    VMC = "0001396009"

    def _vmc(self) -> list[dict[str, object]]:
        return [
            _listing(self.VMC, "VMC", date(2019, 7, 29), "Common Stock"),
            _listing(self.VMC, "New York Stock Exchange", date(2020, 11, 6), "Common Stock"),
            _listing(self.VMC, "VMC", date(2021, 2, 25), "Common Stock"),
            _listing(self.VMC, "New York Stock Exchange", date(2021, 5, 5), "Common Stock"),
            _listing(self.VMC, "VMC", date(2022, 2, 25), "Common Stock"),
        ]

    def test_an_exchange_name_in_the_ticker_field_keeps_the_span(self) -> None:
        resolver = ListingResolver(self._vmc())
        for session in (date(2020, 11, 6), date(2020, 12, 1), date(2021, 6, 1), date(2022, 3, 1)):
            assert resolver.resolve("VMC", session) == self.VMC, session
            assert resolver.holds(self.VMC, session)
        assert resolver.resolve("New York Stock Exchange", date(2020, 12, 1)) is None
        assert resolver.symbols(self.VMC, date(2020, 1, 2), date(2022, 6, 1)) == ["VMC"]
        assert resolver.report.unreadable == 2
        assert "2 unreadable-ticker listings ignored" in resolver.report.summary()

    @pytest.mark.parametrize("junk", ["VAL*", "BAX (NYSE)", "LCINQ (1)", "UPH(1)"])
    def test_a_footnote_marker_is_the_same_ticker(self, junk: str) -> None:
        held = alpaca_symbol(junk)
        assert held is not None
        resolver = ListingResolver(
            [
                _listing("0000000001", held, date(2019, 7, 29), "Common Stock"),
                _listing("0000000001", junk, date(2020, 10, 29), "Common Stock"),
            ]
        )
        assert resolver.resolve(held, date(2021, 1, 4)) == "0000000001"
        assert resolver.symbols("0000000001", START, date(2021, 1, 4)) == [held]
        assert resolver.report.unreadable == 0  # read as the symbol, not kept as junk

    def test_a_junk_row_on_a_rename_day_never_costs_the_new_ticker(self) -> None:
        day = date(2022, 6, 9)
        resolver = ListingResolver(
            [
                _listing("0000000001", "OLD", START, "Common Stock"),
                _listing("0000000001", "NEWT", day, "Common Stock"),
                _listing("0000000001", "New York Stock Exchange", day, "Common Stock"),
            ]
        )
        assert resolver.resolve("NEWT", date(2022, 7, 1)) == "0000000001"
        assert resolver.resolve("OLD", date(2022, 7, 1)) is None
        assert resolver.report.same_day_securities == 0
        assert resolver.report.unreadable == 1

    def test_a_junk_row_after_a_placeholder_still_holds_nothing(self) -> None:
        # Only a readable equity ticker just before is carried on: after a
        # placeholder row (no ticker listed) the junk row is left as it was.
        resolver = ListingResolver(
            [
                _listing("0000000001", "AAA", START, "Common Stock"),
                _listing("0000000001", "N/A", date(2020, 1, 2), "Common Stock"),
                _listing("0000000001", "New York Stock Exchange", date(2021, 1, 4), "Common Stock"),
            ]
        )
        assert resolver.resolve("AAA", date(2021, 6, 1)) is None
        assert resolver.report.unreadable == 0

    def test_a_security_listing_only_junk_is_known_and_never_sent(self) -> None:
        resolver = ListingResolver(
            [_listing("0000000001", "New York Stock Exchange", START, "Common Stock")]
        )
        assert resolver.knows("0000000001")
        assert resolver.report.unreadable == 0

    def test_a_delisted_junk_last_row_still_ends_the_span(self) -> None:
        # quant-auditor on #863: the Form 25 lands on the junk row's listing,
        # keyed under the junk string; rule 7 must still cut the span.
        junk_day = date(2021, 1, 4)
        resolver = ListingResolver(
            [
                _listing("0000000001", "XYZ", date(2019, 1, 2), "Common Stock"),
                _listing("0000000001", "New York Stock Exchange", junk_day, "Common Stock"),
            ],
            _evidence(
                [],
                [
                    _ended(
                        "0000000001",
                        "New York Stock Exchange",
                        "Common Stock",
                        date(2021, 3, 1),
                        valid_from=junk_day,
                    )
                ],
            ),
        )
        assert resolver.resolve("XYZ", date(2021, 2, 1)) == "0000000001"
        assert resolver.resolve("XYZ", date(2022, 6, 1)) is None
        assert resolver.report.ended_spans == 1

    def test_a_junk_row_never_carries_a_same_day_typo_on(self) -> None:
        # code-review on #863: Ford's typo day lists F and FF; a later junk
        # row must be read as F, never as FutureFuel's FF.
        resolver = ListingResolver(
            [
                _listing("ff", "FF", date(2019, 1, 2), "Common Stock"),
                _listing("ford", "F", date(2020, 1, 2), "Common Stock"),
                _listing("ford", "F", date(2020, 4, 1), "Common Stock"),
                _listing("ford", "FF", date(2020, 4, 1), "Common Stock"),
                _listing("ford", "New York Stock Exchange", date(2020, 7, 1), "Common Stock"),
            ]
        )
        assert resolver.resolve("FF", date(2020, 8, 3)) == "ff"
        assert resolver.resolve("F", date(2020, 8, 3)) == "ford"
        assert (resolver.report.unreadable, resolver.report.same_day_typos) == (1, 1)

    def test_a_dropped_junk_row_is_counted_once(self) -> None:
        day = date(2022, 6, 9)
        resolver = ListingResolver(
            [
                _listing("0000000001", "OLD", START, "Common Stock"),
                _listing("0000000001", "NEWT", day, "Common Stock"),
                _listing("0000000001", "New York Stock Exchange", day, "Common Stock"),
            ]
        )
        assert (resolver.report.unreadable, resolver.report.same_day_typos) == (1, 0)

    def test_a_junk_row_never_changes_an_earlier_mapping(self) -> None:
        # No look-ahead: a junk row, and every row after it, change nothing
        # before its day; nor does it hand the ticker to another company.
        cut = date(2020, 11, 6)
        rows = [
            *self._vmc(),
            _listing("0000000009", "VMC", date(2016, 3, 1), "Common Stock"),
        ]
        full = ListingResolver(rows)
        early = ListingResolver([r for r in rows if r["valid_from"] < cut])  # type: ignore[operator]
        sessions = [date(y, m, 1) for y in range(2016, 2023) for m in range(1, 13)]
        for session in (s for s in sessions if s < cut):
            assert full.resolve("VMC", session) == early.resolve("VMC", session), session
        for session in (s for s in sessions if s >= date(2019, 7, 29)):
            assert full.resolve("VMC", session) == self.VMC, session


class _Recorded:
    """Fetchers returning the recorded payloads, and remembering the calls."""

    def __init__(self) -> None:
        self.calls: list[tuple[str, list[str], date, date]] = []

    def bars(self, symbols: list[str], start: date, end: date) -> dict[str, Any]:
        self.calls.append(("bars", symbols, start, end))
        return _json("daily_bars.json")

    def actions(self, symbols: list[str], start: date, end: date) -> Any:
        # Like Alpaca, the window filters on process_date, not ex_date (#101).
        self.calls.append(("actions", symbols, start, end))
        return {
            category: [
                row for row in rows if start <= date.fromisoformat(row["process_date"]) <= end
            ]
            for category, rows in _json("corporate_actions.json").items()
        }


def _settings(**alpaca: object) -> Settings:
    return Settings(_env_file=None, alpaca=alpaca)  # type: ignore[call-arg]


def _reviewed_source(
    rows: list[tuple[str, date, float]], reviewed: list[ReviewedGroup]
) -> AlpacaPriceSource:
    return AlpacaPriceSource(
        ListingResolver([_listing("SEC_DUP", "DUP", date(2020, 1, 2))]),
        fetch_actions=lambda symbols, start, end: {
            "cash_dividends": [
                {
                    "symbol": "DUP",
                    "ex_date": day.isoformat(),
                    "process_date": day.isoformat(),
                    "rate": amount,
                    "id": action_id,
                }
                for action_id, day, amount in rows
            ]
        },
        settings=_settings(),
        reviewed=reviewed,
    )


def _review(action_id: str = "b", amount: float = 0.5) -> ReviewedGroup:
    return ReviewedGroup(
        "SEC_DUP", date(2021, 6, 15), amount, "duplicate", action_id, "DUP", "test"
    )


def test_two_retract_ids_do_not_count_as_kept_partners() -> None:
    day = date(2021, 6, 15)
    source = _reviewed_source([("b", day, 0.5), ("c", day, 0.5)], [_review("b"), _review("c")])
    got = source.corporate_actions(["SEC_DUP"], day, day)
    assert [action.source_action_id for action in got] == ["b", "c"]
    assert source.last_actions_report is not None
    assert source.last_actions_report.reviewed_duplicates_refused == 0


def test_float_noise_is_a_different_exact_amount_key() -> None:
    day = date(2021, 6, 15)
    source = _reviewed_source([("a", day, 0.3), ("b", day, 0.1 + 0.2)], [_review("b", 0.3)])
    got = source.corporate_actions(["SEC_DUP"], day, day)
    assert [action.source_action_id for action in got] == ["a", "b"]


@pytest.mark.parametrize("changed", [(date(2021, 6, 16), 0.5), (date(2021, 6, 15), 0.6)])
def test_reissued_id_with_changed_payment_is_kept(changed: tuple[date, float]) -> None:
    day = date(2021, 6, 15)
    source = _reviewed_source([("a", day, 0.5), ("b", *changed)], [_review()])
    got = source.corporate_actions(["SEC_DUP"], day, date(2021, 6, 16))
    assert [action.source_action_id for action in got] == ["a", "b"]


def test_malformed_reviews_fail_source_construction(monkeypatch: pytest.MonkeyPatch) -> None:
    import tradepartner.adapters.alpaca_prices as prices

    def malformed() -> tuple[ReviewedGroup, ...]:
        return parse_reviews("bad,header\n")

    monkeypatch.setattr(prices, "reviewed_groups", malformed)
    with pytest.raises(ReviewsError, match=r"dividend_reviews\.csv line 1"):
        AlpacaPriceSource(ListingResolver([]), settings=_settings())


class TestAlpacaPriceSource:
    def _source(
        self, recorded: _Recorded, listings: list[dict[str, object]] = LISTINGS, **alpaca: object
    ) -> AlpacaPriceSource:
        return AlpacaPriceSource(
            ListingResolver(listings),
            fetch_bars=recorded.bars,
            fetch_actions=recorded.actions,
            settings=_settings(**alpaca),
        )

    def test_stock_ratio_skip_is_reported_for_ingestion_run(self) -> None:
        payload = {
            "cash_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 0.7},
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 1.0073},
            ],
            "stock_dividends": [
                {"symbol": "SCCO", "ex_date": "2025-02-11", "rate": 1.0073, "id": "stock"},
                {"symbol": "SCCO", "ex_date": "1900-01-01", "rate": 1.0073},
                {"symbol": "SCCO", "ex_date": "2025-02-12", "rate": 1.3, "id": "big"},
            ],
        }
        source = AlpacaPriceSource(
            ListingResolver([_listing("SCCO", "SCCO", START)]),
            fetch_actions=lambda symbols, start, end: payload,
            settings=_settings(),
        )
        actions = source.corporate_actions(["SCCO"], date(2025, 2, 1), date(2025, 2, 28))
        assert [(a.security_id, a.action_type, a.ratio_or_amount) for a in actions] == [
            ("SCCO", ActionType.DIVIDEND, 0.7),
            ("SCCO", ActionType.SPLIT, 1.0073),
        ]
        assert "1 stock-ratio cash row(s) skipped" in source.resolution_summary()
        assert "1 stock-dividend row(s) unusable" in source.resolution_summary()
        assert "1 stock-dividend row(s) stored as split" in source.resolution_summary()
        # #1618: a refused row is named on the run row, never dropped silently.
        assert (
            "1 stock-dividend row(s) refused: SCCO 2025-02-12 1.3 (rate)"
            in source.resolution_summary()
        )

    def test_stock_dividend_max_rate_comes_from_config(self) -> None:
        payload = {
            "stock_dividends": [{"symbol": "CIG", "ex_date": "2024-05-24", "rate": 1.3, "id": "s"}]
        }
        source = AlpacaPriceSource(
            ListingResolver([_listing("CIG", "CIG", START)]),
            fetch_actions=lambda symbols, start, end: payload,
            settings=_settings(stock_dividend_max_rate=1.5),
        )
        actions = source.corporate_actions(["CIG"], date(2024, 5, 1), date(2024, 5, 31))
        assert [(a.action_type, a.ratio_or_amount) for a in actions] == [(ActionType.SPLIT, 1.3)]

    def test_new_actions_use_process_date_range_and_independent_request(self) -> None:
        calls: list[tuple[list[str], date, date]] = []
        payload = {
            "spin_offs": [_spinoff()],
            "name_changes": [_name_change(old_symbol="PARENT", new_symbol="PNEW")],
        }

        def fetch(symbols: list[str], start: date, end: date) -> dict[str, object]:
            calls.append((symbols, start, end))
            return payload

        resolver = ListingResolver(
            [
                _listing("P", "PARENT", START),
                _listing("P", "PNEW", date(2020, 10, 16)),
                _listing("C", "CHILD", date(2020, 9, 29)),
            ]
        )
        source = AlpacaPriceSource(resolver, fetch_actions=fetch, settings=_settings())
        actions = source.corporate_actions(["P", "C"], date(2020, 10, 1), date(2020, 10, 31))
        assert [(a.security_id, a.action_type.value, a.ex_date) for a in actions] == [
            ("C", "spinoff", date(2020, 9, 29))
        ]
        assert source.last_actions_report is not None
        changes = source.symbol_changes(["P"], date(2020, 10, 1), date(2020, 10, 31))
        assert len(changes) == 1 and changes[0].security_id == "P"
        assert len(calls) == 2
        assert source.symbol_changes(["P"], date(2020, 9, 1), date(2020, 9, 30)) == []

    def test_daily_actions_keep_spinoff_without_changing_splits_or_dividends(self) -> None:
        recorded = _Recorded()

        def fetch(symbols: list[str], start: date, end: date) -> dict[str, object]:
            return {
                **recorded.actions(symbols, start, end),
                # #3058: not on AAPL's 2020-08-31 split ex-date, where the
                # split row would be the spin-off's echo and refused.
                "spin_offs": [
                    _spinoff(
                        source_symbol="AAPL",
                        new_symbol="MSFT",
                        ex_date="2020-08-28",
                        process_date="2020-09-04",
                    )
                ],
            }

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(
            ["SEC_AAPL", "SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)
        )
        assert [(a.security_id, a.action_type.value, a.ex_date) for a in actions] == [
            ("SEC_AAPL", "dividend", date(2020, 8, 7)),
            ("SEC_AAPL", "split", date(2020, 8, 31)),
            ("SEC_MSFT", "dividend", date(2020, 8, 19)),
            ("SEC_MSFT", "spinoff", date(2020, 8, 28)),
        ]
        assert source.last_actions_report is not None
        assert any(a.action_type is ActionType.SPINOFF for a in source.last_actions_report.actions)

    def test_malformed_name_change_does_not_fail_daily_actions(self) -> None:
        recorded = _Recorded()

        def fetch(symbols: list[str], start: date, end: date) -> dict[str, object]:
            return {**recorded.actions(symbols, start, end), "name_changes": [{}]}

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31))
        assert [(a.action_type.value, a.ex_date) for a in actions] == [
            ("dividend", date(2020, 8, 7)),
            ("split", date(2020, 8, 31)),
        ]
        # #1506: the daily run's own name-change request counts it, never raises.
        assert source.symbol_changes(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31)) == []
        assert source.last_actions_report is not None
        assert source.last_actions_report.malformed_categories == ("name_changes",)
        assert "malformed name_changes category skipped" in source.resolution_summary()

    def test_malformed_spinoff_does_not_fail_daily_split(self) -> None:
        def fetch(_symbols: list[str], _start: date, _end: date) -> dict[str, object]:
            return {
                "forward_splits": [
                    {
                        "symbol": "AAPL",
                        "ex_date": "2020-08-31",
                        "old_rate": 1,
                        "new_rate": 4,
                    }
                ],
                "spin_offs": [{}],
            }

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31))
        assert [(a.action_type, a.ratio_or_amount) for a in actions] == [(ActionType.SPLIT, 4.0)]
        assert source.last_actions_report is not None
        assert source.last_actions_report.malformed_categories == ("spin_offs",)
        assert "malformed spin_offs category skipped" in source.resolution_summary()

    @pytest.mark.parametrize(
        "error", [ValueError("one id, two rows (#816)"), TypeError("page is not a dict")]
    )
    def test_a_failing_name_change_response_is_counted_not_raised(self, error: Exception) -> None:
        # #1665 safety review: the name-change request itself (not only its
        # parse) never fails the daily run that asked for it.
        def fetch_name_changes(_s: list[str], _a: date, _b: date) -> dict[str, object]:
            raise error

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS),
            fetch_actions=_Recorded().actions,
            fetch_name_changes=fetch_name_changes,
            settings=_settings(),
        )
        assert source.symbol_changes(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31)) == []
        assert source.last_actions_report is not None
        assert source.last_actions_report.malformed_categories == ("name_changes",)

    @pytest.mark.parametrize("error", _PERMANENT_ERRORS)
    def test_a_permanent_error_on_the_name_change_request_raises(self, error: Exception) -> None:
        # #3631: a refused key (401/403), a request we built wrong (422) or
        # a local OSError is not a network blip; it fails the chunk.
        def fetch_name_changes(_s: list[str], _a: date, _b: date) -> dict[str, object]:
            raise error

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS),
            fetch_actions=_Recorded().actions,
            fetch_name_changes=fetch_name_changes,
            settings=_settings(),
        )
        with pytest.raises(type(error)) as raised:
            source.symbol_changes(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31))
        assert raised.value is error

    @pytest.mark.parametrize("error", _TRANSIENT_ERRORS)
    def test_a_transport_error_on_the_name_change_request_is_counted_not_raised(
        self, error: Exception
    ) -> None:
        # #1676: the daily run's own name-change request tolerates a network
        # error: no raise, a warning in the summary, nothing returned.
        def fetch_name_changes(_s: list[str], _a: date, _b: date) -> dict[str, object]:
            raise error

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS),
            fetch_actions=_Recorded().actions,
            fetch_name_changes=fetch_name_changes,
            settings=_settings(),
        )
        assert source.symbol_changes(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31)) == []
        assert source.last_actions_report is not None
        assert source.last_actions_report.unanswered_categories == ("name_changes",)
        assert source.last_actions_report.malformed_categories == ()
        assert "name_changes request unanswered" in source.resolution_summary()

    def test_spinoff_is_kept_when_only_its_parent_is_requested(self) -> None:
        # #1673 (1): a partial request (backfill, replay subset) that asks
        # for the parent alone still returns the parent's spin-off.
        def fetch(_symbols: list[str], _start: date, _end: date) -> dict[str, object]:
            return {
                "spin_offs": [
                    _spinoff(
                        source_symbol="AAPL",
                        new_symbol="MSFT",
                        ex_date="2020-08-31",
                        process_date="2020-09-04",
                    )
                ]
            }

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(["SEC_AAPL"], date(2020, 8, 1), date(2020, 8, 31))
        assert [(a.security_id, a.action_type, a.source_action_id) for a in actions] == [
            ("SEC_MSFT", ActionType.SPINOFF, "SEC_AAPL")
        ]
        assert source.last_actions_report is not None
        assert source.last_actions_report.spinoffs_unrequested == 0
        assert "spin-off(s) of unrequested" not in source.resolution_summary()

    def test_spinoff_of_neither_requested_security_is_counted(self) -> None:
        # #1673 (1): a spin-off whose parent and child were both not asked
        # for is not returned, and is counted on the run report.
        def fetch(_symbols: list[str], _start: date, _end: date) -> dict[str, object]:
            return {
                "spin_offs": [
                    _spinoff(
                        source_symbol="AAPL",
                        new_symbol="MSFT",
                        ex_date="2020-08-31",
                        process_date="2020-09-04",
                    )
                ]
            }

        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
        )
        assert source.corporate_actions(["SEC_KO"], date(2020, 8, 1), date(2020, 8, 31)) == []
        assert source.last_actions_report is not None
        assert source.last_actions_report.spinoffs_unrequested == 1
        assert "1 spin-off(s) of unrequested securities dropped" in source.resolution_summary()

    def test_spinoffs_leave_split_and_dividend_output_identical(self) -> None:
        # #1664 ruling (a): the split and dividend output is byte-identical
        # with a spin-off in the payload, whatever ids the spin-off carries,
        # except (#3058) a split of the parent on the spin-off's own ex-date,
        # its echo, so the spin-off here is dated off AAPL's split day.
        def run(with_spinoff: bool) -> tuple[list[CorporateAction], list[CorporateAction]]:
            recorded = _Recorded()

            def fetch(symbols: list[str], start: date, end: date) -> dict[str, object]:
                payload: dict[str, object] = dict(recorded.actions(symbols, start, end))
                if with_spinoff:
                    payload["spin_offs"] = [
                        _spinoff(
                            source_symbol="AAPL",
                            new_symbol="MSFT",
                            ex_date="2020-08-28",
                            process_date="2020-09-04",
                        )
                    ]
                return payload

            source = AlpacaPriceSource(
                ListingResolver(LISTINGS), fetch_actions=fetch, settings=_settings()
            )
            actions = source.corporate_actions(
                ["SEC_AAPL", "SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)
            )
            assert source.last_actions_report is not None
            others = [a for a in actions if a.action_type is not ActionType.SPINOFF]
            reported = [
                a
                for a in source.last_actions_report.actions
                if a.action_type is not ActionType.SPINOFF
            ]
            return others, reported

        assert run(True) == run(False)
        assert run(False)[0]  # the pin compares real rows

    def test_actions_processed_after_the_window_are_kept(self) -> None:
        # MSFT's dividend goes ex 2020-08-19 but is processed 2020-09-10.
        recorded = _Recorded()
        actions = self._source(recorded).corporate_actions(
            ["SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)
        )
        assert [(a.security_id, a.ex_date) for a in actions] == [("SEC_MSFT", date(2020, 8, 19))]
        assert recorded.calls[-1][3] == date(2020, 11, 29)  # end + 90 days
        # With no lag the process-date window misses it: the defect the lag fixes.
        unpadded = self._source(_Recorded(), actions_process_lag_days=0)
        assert unpadded.corporate_actions(["SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)) == []

    def test_actions_fetch_the_symbol_held_the_session_before_start(self) -> None:
        listings = [_listing("SEC_A", "OLD", START), _listing("SEC_A", "NEW", date(2020, 8, 31))]
        recorded = _Recorded()
        self._source(recorded, listings).corporate_actions(
            ["SEC_A"], date(2020, 8, 31), date(2020, 9, 30)
        )
        assert recorded.calls[-1][1] == ["NEW", "OLD"]

    def test_actions_window_is_padded_on_both_sides(self) -> None:
        recorded = _Recorded()
        self._source(recorded).corporate_actions(["SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31))
        assert recorded.calls[-1][2:] == (date(2020, 5, 3), date(2020, 11, 29))

    def test_reports_reset_on_every_call(self) -> None:
        recorded = _Recorded()
        source = self._source(recorded)
        source.bars(["SEC_AAPL"], date(2020, 8, 3), date(2020, 9, 30))
        assert source.last_bars_report is not None
        assert source.bars([], date(2020, 8, 3), date(2020, 9, 30)) == []
        assert source.last_bars_report is None
        source.corporate_actions(["SEC_AAPL"], date(2020, 8, 3), date(2020, 9, 30))
        assert source.last_actions_report is not None
        with pytest.raises(UnknownSecurityIdError):
            source.corporate_actions(["NOPE"], date(2020, 8, 3), date(2020, 9, 30))
        assert source.last_actions_report is None

    def test_reports_of_the_last_call_are_kept(self) -> None:
        recorded = _Recorded()
        source = self._source(
            recorded, listings=[*LISTINGS[1:], _listing("SEC_AAPL", "AAPL", date(2020, 9, 1))]
        )
        source.bars(["SEC_AAPL"], date(2020, 8, 3), date(2020, 9, 30))
        assert source.last_bars_report is not None
        assert ("AAPL", date(2020, 8, 31)) in source.last_bars_report.unresolved
        source.corporate_actions(["SEC_AAPL"], date(2020, 9, 1), date(2020, 9, 30))
        assert source.last_actions_report is not None

    def test_bars_by_security_id_in_range(self) -> None:
        recorded = _Recorded()
        bars = self._source(recorded).bars(["SEC_AAPL"], date(2020, 8, 27), date(2020, 8, 31))
        assert [(b.security_id, b.session) for b in bars] == [
            ("SEC_AAPL", date(2020, 8, 27)),
            ("SEC_AAPL", date(2020, 8, 28)),
            ("SEC_AAPL", date(2020, 8, 31)),
        ]
        assert recorded.calls == [("bars", ["AAPL"], date(2020, 8, 27), date(2020, 8, 31))]

    def test_actions_by_security_id_in_range(self) -> None:
        recorded = _Recorded()
        actions = self._source(recorded).corporate_actions(
            ["SEC_AAPL", "SEC_MSFT"], date(2020, 8, 1), date(2020, 8, 31)
        )
        assert [(a.security_id, a.action_type.value, a.ex_date) for a in actions] == [
            ("SEC_AAPL", "dividend", date(2020, 8, 7)),
            ("SEC_AAPL", "split", date(2020, 8, 31)),
            ("SEC_MSFT", "dividend", date(2020, 8, 19)),
        ]

    def test_unknown_id_raises(self) -> None:
        with pytest.raises(UnknownSecurityIdError):
            self._source(_Recorded()).bars(["AAPL"], date(2020, 8, 3), date(2020, 8, 31))

    def test_empty_ids_fetch_nothing(self) -> None:
        recorded = _Recorded()
        assert self._source(recorded).bars([], date(2020, 8, 3), date(2020, 8, 31)) == []
        assert recorded.calls == []

    def test_bare_string_ids_raise(self) -> None:
        with pytest.raises(TypeError):
            self._source(_Recorded()).bars("SEC_AAPL", date(2020, 8, 3), date(2020, 8, 31))

    def test_no_record_is_stamped_early(self) -> None:
        recorded = _Recorded()
        source = self._source(recorded)
        ids = [row["security_id"] for row in LISTINGS]
        for bar in source.bars(ids, date(2020, 8, 3), date(2020, 9, 30)):
            assert bar.known_at == bar_known_at(bar.session)
        for action in source.corporate_actions(ids, date(2020, 8, 3), date(2020, 9, 30)):
            assert action.known_at == action_first_seen_known_at(action.ex_date)


class TestAlpacaSymbols:
    """#737: a master ticker goes to Alpaca only in Alpaca's symbol form.

    alpaca-py comma-joins every symbol into one `symbols=` parameter of one
    request and raises `APIError` for the whole call on any error status, so
    one invalid symbol is taken to fail the whole chunk: such a ticker is
    never sent. Its security gets no bars under it, never another's."""

    @pytest.mark.parametrize(
        ("ticker", "symbol"),
        [
            ("AAPL", "AAPL"),
            ("BRK.B", "BRK.B"),
            ("NKTX ", "NKTX"),
            ('"""CDTX"""', "CDTX"),
            ("'XOM'", "XOM"),
            ("Caap", "CAAP"),
            ("LEDs", "LEDS"),
            ("CRD-A", "CRD.A"),
            ("GEF-B", "GEF.B"),
            ("BRK/B", "BRK.B"),
            ("crd-a", "CRD.A"),
            ("BF.B", "BF.B"),
            ("bf-b", "BF.B"),
            # #844: a footnote marker or an exchange in brackets after it.
            ("VAL*", "VAL"),
            ("DNR*", "DNR"),
            ("CVIAQ*", "CVIAQ"),
            ("BAX (NYSE)", "BAX"),
            ("UPH(1)", "UPH"),
            ("LCINQ (1)", "LCINQ"),
            ("QTEKQ (1) ", "QTEKQ"),
            ("ABC (Nasdaq GS)", "ABC"),
            ("ABC (NYSE American)", "ABC"),
        ],
    )
    def test_safe_spellings_become_the_alpaca_symbol(self, ticker: str, symbol: str) -> None:
        assert alpaca_symbol(ticker) == symbol

    @pytest.mark.parametrize(
        "ticker",
        [
            "New York Stock Exchange",
            "Trading SymbolSLP",
            "*",
            "(NYSE)",
            # quant-auditor on #863: a bracketed class or series is no footnote.
            "HEI (A)",
            "BRK (A)",
            "GOOG (Class C)",
            "BAC (Series L)",
            "XYZ (Pfd)",
            "F (2029)",  # code-review on #863: a year is no footnote
            "F&G",
            "C/28",
            "CUBI/PC",
            "AAPL,MSFT",
            "",
            "  ",
            "-",
            "1234",
            "BRK..B",
            "BRK.",
            ".B",
            "CRD-A-B",
            "\ufb01t",  # the ligature 'fi' upper-cases to 'FIT'
            "\u00c9CO",
        ],
    )
    def test_anything_else_is_not_an_alpaca_symbol(self, ticker: str) -> None:
        assert alpaca_symbol(ticker) is None

    @pytest.mark.parametrize(
        "ticker", ["C27C", "PG25", "PCAR26", "DE22B", "PTN1", "CK0000731288", "ABC.B1", "AB1-C"]
    )
    def test_a_ticker_with_a_digit_is_not_an_alpaca_symbol(self, ticker: str) -> None:
        # #792: from 2019-08 cover pages bring 510 tickers with digits (notes
        # such as Citi's C27C); Alpaca rejected every one alone, none had bars.
        assert alpaca_symbol(ticker) is None

    def test_a_note_ticker_is_never_sent_and_is_named(self) -> None:
        listings = [
            _listing("SEC_AAPL", "AAPL", START),
            _listing("SEC_C_NOTE", "C27C", START),
            _listing("SEC_BRK", "BRK.B", START),
        ]
        calls: list[list[str]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append(symbols)
            return self._bars_under({"BRK.B": "KO"})

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=fetch, settings=_settings()
        )
        bars = source.bars(
            ["SEC_AAPL", "SEC_C_NOTE", "SEC_BRK"], date(2020, 8, 3), date(2020, 8, 7)
        )
        assert calls == [["AAPL", "BRK.B"]]
        assert {b.security_id for b in bars} == {"SEC_AAPL", "SEC_BRK"}
        assert source.last_excluded_symbols == ("C27C",)
        assert "'C27C'" in source.symbol_summary()

    @staticmethod
    def _bars_under(symbols: dict[str, str]) -> dict[str, Any]:
        """The recorded payload with each `{new: recorded}` symbol's rows
        served under `new` as well."""
        payload = _json("daily_bars.json")
        for new, recorded in symbols.items():
            payload["bars"][new] = copy.deepcopy(payload["bars"][recorded])
        return payload

    def test_an_invalid_ticker_is_never_sent_and_is_named(self) -> None:
        listings = [
            _listing("SEC_AAPL", "AAPL", START),
            _listing("SEC_CRD", "CRD-A", START),
            _listing("SEC_FG", "F&G", START),
        ]
        calls: list[list[str]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append(symbols)
            return self._bars_under({"CRD.A": "KO"})

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=fetch, settings=_settings()
        )
        bars = source.bars(["SEC_AAPL", "SEC_CRD", "SEC_FG"], date(2020, 8, 3), date(2020, 8, 7))
        assert calls == [["AAPL", "CRD.A"]]
        assert {b.security_id for b in bars} == {"SEC_AAPL", "SEC_CRD"}
        crd = [b for b in bars if b.security_id == "SEC_CRD"]
        assert len(crd) == 5 and crd[0].close == _json("daily_bars.json")["bars"]["KO"][0]["c"]
        assert source.last_excluded_symbols == ("F&G",)
        assert "1 master ticker(s) not sent to Alpaca, not Alpaca symbols: 'F&G'" in (
            source.symbol_summary()
        )

    def test_only_invalid_tickers_fetch_nothing(self) -> None:
        recorded = _Recorded()
        source = AlpacaPriceSource(
            ListingResolver([_listing("SEC_X", "New York Stock Exchange", START)]),
            fetch_bars=recorded.bars,
            fetch_actions=recorded.actions,
            settings=_settings(),
        )
        assert source.bars(["SEC_X"], date(2020, 8, 3), date(2020, 8, 7)) == []
        assert source.corporate_actions(["SEC_X"], date(2020, 8, 3), date(2020, 8, 7)) == []
        assert recorded.calls == []
        assert source.last_excluded_symbols == ("New York Stock Exchange",)

    def test_actions_are_asked_and_resolved_under_the_alpaca_symbol(self) -> None:
        listings = [_listing("SEC_CRD", "CRD-A", START)]
        calls: list[list[str]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append(symbols)
            row = {**_json("corporate_actions.json")["cash_dividends"][0], "symbol": "CRD.A"}
            return {"cash_dividends": [row]}

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_actions=fetch, settings=_settings()
        )
        actions = source.corporate_actions(["SEC_CRD"], date(2020, 8, 3), date(2020, 8, 31))
        assert calls == [["CRD.A"]]
        assert [(a.security_id, a.ex_date) for a in actions] == [("SEC_CRD", date(2020, 8, 7))]

    def test_two_spellings_are_one_ticker_to_the_resolver(self) -> None:
        # 'CRD-A' and 'CRD.A' are one Alpaca symbol, so one ticker: the
        # newer listing takes it, as for any reused ticker.
        listings = [
            _listing("SEC_OLD", "CRD-A", START),
            _listing("SEC_NEW", "CRD.A", date(2020, 1, 2)),
        ]

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            return self._bars_under({"CRD.A": "KO"})

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=fetch, settings=_settings()
        )
        bars = source.bars(["SEC_OLD", "SEC_NEW"], date(2020, 8, 3), date(2020, 8, 7))
        assert {b.security_id for b in bars} == {"SEC_NEW"}

    def test_a_spelling_variant_is_still_contested(self) -> None:
        # quant-auditor pass 1 on #760: X held 'META ' (trailing space) before
        # FB renamed into META. Alpaca serves FB's history under META on X's
        # dates; they must stay unassigned, as they do for X spelled 'META'.
        for spelling in ("META", "META ", "meta"):
            listings = [
                _listing("SEC_X", spelling, START),
                _listing("SEC_X", "XNEW", date(2020, 11, 2)),  # live at the rename (#1696)
                _listing("SEC_FB", "FB", START),
                _listing("SEC_FB", "META", date(2020, 10, 1)),
            ]

            def fetch(
                symbols: list[str], start: date, end: date, *, asof: date | None = None
            ) -> dict[str, Any]:
                return self._bars_under({"META": "KO"})

            source = AlpacaPriceSource(
                ListingResolver(listings), fetch_bars=fetch, settings=_settings()
            )
            assert source.bars(["SEC_X"], date(2020, 8, 3), date(2020, 8, 7)) == [], spelling
            assert source.last_bars_report is not None
            assert ("META", date(2020, 8, 3)) in source.last_bars_report.unresolved

    def test_two_spellings_of_one_security_resolve_to_it(self) -> None:
        listings = [
            _listing("SEC_CAAP", "Caap", START),
            _listing("SEC_CAAP", "CAAP", date(2020, 8, 5)),
        ]
        calls: list[list[str]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append(symbols)
            return self._bars_under({"CAAP": "KO"})

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=fetch, settings=_settings()
        )
        bars = source.bars(["SEC_CAAP"], date(2020, 8, 3), date(2020, 8, 7))
        assert calls == [["CAAP"]]
        assert [b.session.day for b in bars] == [3, 4, 5, 6, 7]
        assert {b.security_id for b in bars} == {"SEC_CAAP"}

    def test_two_spellings_from_one_day_resolve_to_nothing(self) -> None:
        # code-review on #760: two securities whose spellings are one symbol
        # from the same day are ambiguous: their rows go to nobody, and the
        # chunk goes on rather than raising.
        listings = [_listing("SEC_A", "Caap", START), _listing("SEC_B", "CAAP", START)]

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            return self._bars_under({"CAAP": "KO"})

        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=fetch, settings=_settings()
        )
        assert source.bars(["SEC_A", "SEC_B"], date(2020, 8, 3), date(2020, 8, 7)) == []
        assert source.last_bars_report is not None
        assert ("CAAP", date(2020, 8, 3)) in source.last_bars_report.unresolved

    def test_a_placeholder_word_never_joins_a_real_symbol(self) -> None:
        # 'true' is a placeholder (#735) and keeps its spelling: upper-casing
        # it would make it TrueCar's TRUE.
        listings = [
            _listing("SEC_TRUE", "TRUE", START),
            _listing("SEC_P", "true", date(2020, 1, 2)),
        ]
        resolver = ListingResolver(listings)
        assert resolver.resolve("TRUE", date(2020, 8, 3)) == "SEC_TRUE"
        assert resolver.symbols("SEC_P", START, date(2020, 8, 7)) == []

    def test_the_run_line_names_the_tickers_not_sent_last(self) -> None:
        listings = [_listing("SEC_AAPL", "AAPL", START), _listing("SEC_FG", "F&G", START)]
        source = AlpacaPriceSource(
            ListingResolver(listings), fetch_bars=_Recorded().bars, settings=_settings()
        )
        source.bars(["SEC_AAPL", "SEC_FG"], date(2020, 8, 3), date(2020, 8, 7))
        assert source.resolution_summary().endswith(
            "; 1 master ticker(s) not sent to Alpaca, not Alpaca symbols: 'F&G'"
        )

    def test_a_valid_ticker_alone_names_no_exclusion(self) -> None:
        source = AlpacaPriceSource(
            ListingResolver(LISTINGS), fetch_bars=_Recorded().bars, settings=_settings()
        )
        source.bars(["SEC_AAPL"], date(2020, 8, 3), date(2020, 8, 7))
        assert source.last_excluded_symbols == ()
        assert source.symbol_summary() == ""


class TestSameDayTypoRule:
    """#846: the rule `ListingResolver` uses to tell a cover-page typo
    from a genuine same-day pair, shared with `health._overlapping_listings`
    so the two can never drift."""

    def test_the_held_ticker_in_the_pair_is_a_typo(self) -> None:
        assert is_same_day_typo("FF", {"F", "FF"}) is True

    def test_neither_ticker_held_is_a_genuine_pair(self) -> None:
        assert is_same_day_typo("FF", {"F", "FFX"}) is False

    def test_no_ticker_held_before_is_a_genuine_pair(self) -> None:
        assert is_same_day_typo(None, {"F", "FF"}) is False


class TestSameAlpacaSymbolFold:
    """#846: MOTV U / MOTV.U is one Alpaca symbol under two filer
    spellings of a unit's one-letter suffix, the same fold
    `alpaca_symbol` already does for `-` and `/` (`CRD-A`, `CRD.A`)."""

    @pytest.mark.parametrize(
        ("one", "other"),
        [
            ("MOTV U", "MOTV.U"),
            ("MOTV.U", "MOTV U"),
            ("BRK B", "BRK.B"),
            ("crd a", "CRD.A"),
            ("BAX (NYSE)", "BAX"),  # #844: a bracketed exchange after the symbol
        ],
    )
    def test_a_space_class_suffix_is_the_dot_spelling(self, one: str, other: str) -> None:
        assert same_alpaca_symbol(one, other) is True

    @pytest.mark.parametrize(
        ("one", "other"),
        [("HACAR", "HCACR"), ("CLCR", "CLRC"), ("F", "FF"), ("BAX (NYSE)", "BAXX")],
    )
    def test_different_tickers_are_not_one_symbol(self, one: str, other: str) -> None:
        assert same_alpaca_symbol(one, other) is False


class TestClassSymbols:
    """#1219: a NYSE cover page writes a class ticker without the dot (`BFB`),
    Alpaca serves `BF.B`. `alpaca.class_symbols` names the pairs; nothing is
    guessed from the spelling (CVNA, UAA and WLYB are real undotted symbols)."""

    BF = "0000014693:class-b-common-stock-nonvoting"
    DAYS: ClassVar[list[date]] = [date(2024, 6, 3), date(2024, 6, 4)]
    MAP: ClassVar[dict[str, str]] = {"BFB": "BF.B"}

    def _listing(self, ticker: str = "BFB", exchange: str | None = "NYSE") -> dict[str, object]:
        row = _listing(self.BF, ticker, date(2019, 8, 28), "Class B Common Stock (nonvoting)")
        if exchange is not None:
            row["exchange"] = exchange
        return row

    def _asked(self, *rows: dict[str, object], class_symbols: dict[str, str] | None) -> list[str]:
        asked: list[list[str]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            asked.append(symbols)
            return {"feed": "sip", "bars": {}}

        resolver = ListingResolver(rows, class_symbols=class_symbols)
        AlpacaPriceSource(resolver, fetch_bars=fetch, settings=_settings()).bars(
            [self.BF], self.DAYS[0], self.DAYS[1]
        )
        return asked[0]

    def test_the_nyse_class_ticker_is_asked_in_alpaca_form_and_fills(self) -> None:
        payload = {"feed": "sip", "bars": {"BF.B": [_row(d, 50.0) for d in self.DAYS]}}
        source = AlpacaPriceSource(
            ListingResolver([self._listing()], class_symbols=self.MAP),
            fetch_bars=lambda symbols, start, end: payload,
            settings=_settings(),
        )
        bars = source.bars([self.BF], self.DAYS[0], self.DAYS[1])
        assert [(b.security_id, b.session) for b in bars] == [(self.BF, d) for d in self.DAYS]

    def test_without_the_map_the_undotted_ticker_is_asked(self) -> None:
        assert self._asked(self._listing(), class_symbols=None) == ["BFB"]
        assert self._asked(self._listing(), class_symbols=self.MAP) == ["BF.B"]

    def test_only_a_nyse_listing_takes_the_mapped_symbol(self) -> None:
        for exchange in ("NASDAQ", "NYSE_AMERICAN", None):
            assert self._asked(self._listing(exchange=exchange), class_symbols=self.MAP) == ["BFB"]

    def test_an_unlisted_ticker_is_never_dotted(self) -> None:
        row = _listing("0000000007", "WLYB", date(2019, 8, 28), "Class B Common Stock")
        row["exchange"] = "NYSE"
        resolver = ListingResolver([row], class_symbols=self.MAP)
        assert resolver.symbols("0000000007", date(2024, 1, 2), date(2024, 1, 3)) == ["WLYB"]

    def test_no_bar_before_the_listing_starts(self) -> None:
        resolver = ListingResolver([self._listing()], class_symbols=self.MAP)
        assert resolver.resolve("BF.B", date(2019, 8, 27)) is None
        assert resolver.resolve("BF.B", date(2019, 8, 28)) == self.BF

    def test_a_delisting_is_keyed_to_the_mapped_symbol(self) -> None:
        end = {**self._listing(), "status": "delisted", "effective_on": date(2024, 6, 4)}
        end.update(end_session=None, delisting_filed_at=None)
        evidence = registrant_evidence(
            [],
            [end],
            as_of=date(2024, 6, 1),
            quiet_after_days=90,
            transfer_window_sessions=5,
            class_symbols=self.MAP,
        )
        assert evidence.delisted_listings[self.BF] == (
            (date(2019, 8, 28), "BF.B", date(2024, 6, 4)),
        )

    def test_the_default_config_names_the_five_known_pairs(self) -> None:
        assert _settings().alpaca.class_symbols == {
            "BFA": "BF.A",
            "BFB": "BF.B",
            "BIOB": "BIO.B",
            "HVTA": "HVT.A",
            "WSOB": "WSO.B",
        }

    def test_bio_rads_lower_case_class_letter_asks_bio_b(self) -> None:
        """#3082: Bio-Rad's cover pages wrote class B as `BIOb` (NYSE) from
        2019-08-06 to 2024-02-16; folded it is `BIOB`, no Alpaca symbol, so
        the class had no bars on that span. The default map asks `BIO.B`."""
        bio_b = "0000012208:class-b-common-stock"
        row = _listing(bio_b, "BIOb", date(2019, 8, 6), "Class B Common Stock")
        row["exchange"] = "NYSE"
        resolver = ListingResolver([row], class_symbols=_settings().alpaca.class_symbols)
        assert resolver.symbols(bio_b, date(2020, 1, 2), date(2020, 1, 3)) == ["BIO.B"]
        assert resolver.resolve("BIO.B", date(2020, 1, 2)) == bio_b
        assert resolver.resolve("BIOB", date(2020, 1, 2)) is None

    def test_semileds_trailing_lower_case_is_no_class_letter(self) -> None:
        """`LEDs` (SemiLEDs, Nasdaq `LEDS`) is the store's other trailing
        lower-case ticker: no spelling rule, so it keeps its own symbol."""
        row = _listing("0001333822", "LEDs", date(2019, 11, 20), "Common Stock")
        row["exchange"] = "NASDAQ"
        resolver = ListingResolver([row], class_symbols=_settings().alpaca.class_symbols)
        assert resolver.symbols("0001333822", date(2020, 1, 2), date(2020, 1, 3)) == ["LEDS"]


class TestAsofPerSpan:
    """#1314: without `asof`, Alpaca maps a symbol to today's holder, so a
    reused ticker serves the later company's history on the old company's
    dates (VAL: Valspar's 2017 sessions priced as Valaris). Each security
    whose span is not the ticker's latest, open span is asked with an
    `asof` inside its own span; a symbol Alpaca names for no company then
    falls back to a request without one."""

    OLD = "0000000001"  # Valspar, VAL until the ticker passed on
    NEW = "0000000002"  # Valaris, VAL from 2018
    SPAN = date(2016, 1, 4)
    TAKEN = date(2018, 1, 2)
    DAYS: ClassVar[list[date]] = [date(2017, 6, 5), date(2017, 6, 6), date(2017, 6, 7)]
    LATER: ClassVar[list[date]] = [date(2018, 6, 4), date(2018, 6, 5)]
    LISTINGS: ClassVar[list[dict[str, object]]] = [
        _listing(OLD, "VAL", SPAN),
        _listing(NEW, "VAL", TAKEN),
        _listing("SEC_AAPL", "AAPL", START),
    ]

    class _Alpaca:
        """A fake Alpaca: `holders` maps (symbol, asof or None) to the
        company it names; `prices` that company's closes by session."""

        def __init__(
            self,
            holders: dict[tuple[str, date | None], str],
            prices: dict[str, dict[date, float]],
        ) -> None:
            self.holders = holders
            self.prices = prices
            self.calls: list[tuple[list[str], date, date, date | None]] = []

        def __call__(
            self, symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            self.calls.append((symbols, start, end, asof))
            bars: dict[str, list[dict[str, object]]] = {}
            for symbol in symbols:
                key = (symbol, None if asof is None else asof)
                company = self.holders.get(key)
                if company is None and asof is not None:
                    company = next(
                        (
                            c
                            for (s, a), c in self.holders.items()
                            if s == symbol and a and a <= asof
                        ),
                        None,
                    )
                if company is None:
                    continue
                rows = [
                    _row(day, close)
                    for day, close in sorted(self.prices[company].items())
                    if start <= day <= end
                ]
                if rows:
                    bars[symbol] = rows
            return {"feed": "sip", "bars": bars}

    def _alpaca(self) -> TestAsofPerSpan._Alpaca:
        old = {d: 110.0 for d in self.DAYS}
        new = {d: 6.0 for d in [*self.DAYS, *self.LATER]}  # history copied back (#104)
        return self._Alpaca(
            {("VAL", None): "valaris", ("VAL", self.SPAN): "valspar", ("AAPL", None): "apple"},
            {"valspar": old, "valaris": new, "apple": {d: 300.0 for d in self.DAYS}},
        )

    def _source(self, fetch: Any, listings: list[dict[str, object]] | None = None) -> Any:
        return AlpacaPriceSource(
            ListingResolver(self.LISTINGS if listings is None else listings),
            fetch_bars=fetch,
            settings=_settings(),
        )

    def test_a_reused_ticker_gets_the_old_company_bars_with_asof(self) -> None:
        alpaca = self._alpaca()
        bars = self._source(alpaca).bars([self.OLD], self.DAYS[0], self.DAYS[-1])
        assert [(b.security_id, b.session, b.close) for b in bars] == [
            (self.OLD, d, 110.0) for d in self.DAYS
        ]
        asof = self.SPAN + timedelta(days=7)  # alpaca.asof_offset_days after the span starts
        assert alpaca.calls == [(["VAL"], self.DAYS[0], self.DAYS[-1], asof)]

    def test_the_known_at_is_still_the_session_close(self) -> None:
        bars = self._source(self._alpaca()).bars([self.OLD], self.DAYS[0], self.DAYS[-1])
        assert [b.known_at for b in bars] == [bar_known_at(d) for d in self.DAYS]

    def test_today_holder_rows_on_the_old_dates_are_dropped(self) -> None:
        alpaca = self._alpaca()
        bars = self._source(alpaca).bars(
            [self.OLD, self.NEW, "SEC_AAPL"], self.DAYS[0], self.LATER[-1]
        )
        closes = {(b.security_id, b.session): b.close for b in bars}
        assert closes == {
            **{(self.OLD, d): 110.0 for d in self.DAYS},
            **{(self.NEW, d): 6.0 for d in self.LATER},
            **{("SEC_AAPL", d): 300.0 for d in self.DAYS},
        }
        # Today's holders share one request without asof, as before.
        assert [c for c in alpaca.calls if c[3] is None] == [
            (["AAPL", "VAL"], self.DAYS[0], self.LATER[-1], None)
        ]

    def test_an_ended_span_is_asked_with_asof_though_no_store_listing_took_it(self) -> None:
        # The security renamed away from WTRE; an issuer the store never saw
        # holds WTRE today (Watford, #1314).
        listings = [_listing(self.OLD, "WTRE", self.SPAN), _listing(self.OLD, "WTX", self.TAKEN)]
        alpaca = self._Alpaca(
            {("WTRE", None): "later", ("WTRE", self.SPAN): "watford"},
            {"later": {d: 9.0 for d in self.DAYS}, "watford": {d: 30.0 for d in self.DAYS}},
        )
        bars = self._source(alpaca, listings).bars([self.OLD], self.DAYS[0], self.DAYS[-1])
        assert {b.close for b in bars} == {30.0}

    def test_a_symbol_asof_names_no_company_falls_back_to_no_asof(self) -> None:
        # DAVE, AMCI, MBC, STRN, SMLR (#1314, #1311): asof returns nothing.
        alpaca = self._alpaca()
        del alpaca.holders[("VAL", self.SPAN)]
        alpaca.prices["valaris"] = {d: 110.0 for d in self.DAYS}
        source = self._source(alpaca)
        bars = source.bars([self.OLD], self.DAYS[0], self.DAYS[-1])
        assert [(b.security_id, b.close) for b in bars] == [(self.OLD, 110.0)] * 3
        asof = self.SPAN + timedelta(days=7)
        assert alpaca.calls == [
            (["VAL"], self.DAYS[0], self.DAYS[-1], asof),
            (["VAL"], self.SPAN, self.DAYS[-1], asof),  # does Alpaca know it at all?
            (["VAL"], self.DAYS[0], self.DAYS[-1], None),
        ]
        assert all(call[2] <= self.DAYS[-1] for call in alpaca.calls)  # never past the window
        assert "1 symbol(s) asked without asof" in source.resolution_summary()

    def test_an_empty_window_of_a_known_company_does_not_fall_back(self) -> None:
        # Span lag (TOPW, #1314): the company stopped trading before its span
        # ended; a window after its last bar must not take today's holder.
        alpaca = self._alpaca()
        source = self._source(alpaca)
        late = [date(2017, 8, 14), date(2017, 8, 15)]
        alpaca.prices["valaris"].update({d: 6.0 for d in late})
        assert source.bars([self.OLD], late[0], late[-1]) == []
        assert all(call[3] is not None for call in alpaca.calls)
        assert source.bars([self.OLD], late[0], late[-1]) == []  # served once: no new probe
        assert len(alpaca.calls) == 3

    def test_no_fallback_for_a_span_a_later_renamer_took_the_ticker_after(self) -> None:
        # #1696: OLD's VAL span ended before NEW renamed into VAL, so it is
        # not contested; when asof names no company, a request without asof
        # would serve NEW's copied history on OLD's dates: nothing is stored.
        listings = [
            _listing(self.OLD, "VAL", self.SPAN),
            _listing(self.OLD, "N/A", date(2017, 12, 1)),  # OLD's VAL span ends
            _listing(self.NEW, "VALX", self.SPAN),
            _listing(self.NEW, "VAL", self.TAKEN),  # a rename into VAL
        ]
        alpaca = self._alpaca()
        del alpaca.holders[("VAL", self.SPAN)]
        source = self._source(alpaca, listings)
        assert source._resolver.contested_spans == ()
        assert source.bars([self.OLD], self.DAYS[0], self.DAYS[-1]) == []
        assert all(call[3] is not None for call in alpaca.calls)  # never asked without asof
        assert "1 symbol(s) unknown at asof and taken by a later renamer" in (
            source.resolution_summary()
        )
        alpaca.holders[("VAL", self.SPAN)] = "valspar"  # Alpaca knows it: its own bars
        bars = self._source(alpaca, listings).bars([self.OLD], self.DAYS[0], self.DAYS[-1])
        assert [(b.security_id, b.close) for b in bars] == [(self.OLD, 110.0)] * 3

    def test_the_resolver_names_no_asof_for_the_latest_open_span(self) -> None:
        resolver = ListingResolver(self.LISTINGS)
        assert resolver.asof(self.NEW, "VAL", 7) is None
        assert resolver.asof("SEC_AAPL", "AAPL", 7) is None
        assert resolver.asof(self.OLD, "VAL", 7) == self.SPAN + timedelta(days=7)

    def test_the_asof_stays_inside_a_short_span(self) -> None:
        listings = [
            _listing(self.OLD, "VAL", self.SPAN),
            _listing(self.NEW, "VAL", date(2016, 1, 7)),
        ]
        assert ListingResolver(listings).asof(self.OLD, "VAL", 7) == date(2016, 1, 6)


class TestRule8Handover:
    """Rule 8 (#1314 item 2, spec acceptance "Span lag"): S's span of T ends
    on the session after its last bar L when another company's span of T
    starts on D more than `master.transfer_window_sessions` sessions later;
    T resolves to nobody from there, or to the new issuer's first-span lead."""

    S = "0000000011"  # Top Win, TOPW from 2020-01-02
    N = "0000000022"  # the later TOPW holder, its first cover page on D
    START = date(2020, 1, 2)
    D = date(2020, 6, 1)
    L = date(2020, 4, 1)  # S's last bar
    H = date(2020, 4, 2)

    def _resolver(
        self,
        last: date | None = L,
        *,
        listings: list[dict[str, object]] | None = None,
        evidence: RegistrantEvidence | None = None,
        first_sessions: dict[str, date] | None = None,
    ) -> ListingResolver:
        asked: list[tuple[str, date, date]] = []

        def last_bar(security_id: str, start: date, before: date) -> date | None:
            asked.append((security_id, start, before))
            return last if security_id != self.N else None

        rows = listings or [_listing(self.S, "TOPW", self.START), _listing(self.N, "TOPW", self.D)]
        resolver = ListingResolver(
            rows,
            evidence,
            first_sessions=first_sessions,
            last_bar=last_bar,
            handover_sessions=5,
        )
        self.asked = asked
        return resolver

    def test_a_ended_on_the_session_after_the_last_bar(self) -> None:
        resolver = self._resolver()
        assert resolver.resolve("TOPW", self.L) == self.S
        assert resolver.resolve("TOPW", self.H) is None
        assert resolver.resolve("TOPW", date(2020, 5, 29)) is None
        assert resolver.resolve("TOPW", self.D) == self.N
        assert [(h.ticker, h.start, h.end) for h in resolver.handovers(self.S)] == [
            ("TOPW", self.H, self.D)
        ]
        assert self.asked == [(self.S, self.START, self.D)]
        assert resolver.report.handover_spans == 1
        assert "1 spans ended where another issuer took the ticker" in resolver.report.summary()

    def test_a_the_new_issuers_first_span_lead_fills_from_the_hand_over(self) -> None:
        first = {self.N: date(2020, 1, 15)}  # its S-1, before H
        resolver = self._resolver(first_sessions=first)
        assert resolver.lead("TOPW", date(2020, 4, 15)) == self.N
        assert resolver.lead("TOPW", self.L) is None  # S's session
        assert resolver.report.first_span_clipped == 1
        assert resolver.report.first_span_refused == 0
        # Without rule 8 the lead is refused whole: S's span covers its window.
        plain = ListingResolver(
            [_listing(self.S, "TOPW", self.START), _listing(self.N, "TOPW", self.D)],
            first_sessions=first,
        )
        assert plain.lead("TOPW", date(2020, 4, 15)) is None
        assert plain.report.first_span_refused == 1

    @pytest.mark.parametrize(
        "last",
        [date(2020, 5, 22), date(2020, 5, 29), None],  # 4 sessions between; bars to D; none
    )
    def test_b_a_short_gap_bars_to_d_or_no_bar_change_nothing(self, last: date | None) -> None:
        resolver = self._resolver(last)
        assert resolver.resolve("TOPW", date(2020, 5, 28)) == self.S
        assert resolver.handovers(self.S) == ()
        assert resolver.report.handover_spans == 0

    @pytest.mark.parametrize("later", ["0000000011:class-b", "0000000011@2020-06-01"])
    def test_b_a_later_span_of_the_same_company_changes_nothing(self, later: str) -> None:
        resolver = self._resolver(
            listings=[_listing(self.S, "TOPW", self.START), _listing(later, "TOPW", self.D)]
        )
        assert resolver.handovers(self.S) == ()
        assert self.asked == []

    def test_c_a_span_already_ended_before_d_is_unchanged(self) -> None:
        resolver = self._resolver(
            listings=[
                _listing(self.S, "TOPW", self.START),
                _listing(self.S, "TOPX", date(2020, 3, 2)),  # its own next row
                _listing(self.N, "TOPW", self.D),
            ]
        )
        assert resolver.handovers(self.S) == ()
        assert resolver.resolve("TOPW", date(2020, 2, 28)) == self.S
        assert resolver.resolve("TOPW", date(2020, 3, 2)) is None

    def test_d_a_co_registrant_claim_on_s_changes_nothing(self) -> None:
        resolver = ListingResolver(
            AEP_LISTINGS,
            _evidence(AEP_FACTS),
            last_bar=lambda sid, start, before: date(2026, 6, 1),
            handover_sessions=5,
        )
        assert resolver.handovers(AEP) == ()
        assert resolver.resolve("AEP", date(2026, 9, 15)) == AEP

    def test_d_a_disputed_claim_on_s_changes_nothing(self) -> None:
        resolver = ListingResolver(
            MGEE_LISTINGS,
            _evidence(UNPROVEN_FACTS),
            last_bar=lambda sid, start, before: date(2025, 6, 2),
            handover_sessions=5,
        )
        assert resolver.handovers(MGEE) == ()
        assert resolver.report.disputed_spans == 1

    def test_fill_resolve_lands_the_window_on_s_never_on_a_lead(self) -> None:
        resolver = self._resolver(first_sessions={self.N: date(2020, 1, 15)})
        day = date(2020, 4, 15)
        assert resolver.fill_resolve("TOPW", day) == self.S
        assert resolver.fill_resolve("TOPW", self.D) == self.N
        assert resolver.symbols(self.S, day, day) == []
        assert resolver.symbols(self.S, day, day, handovers=True) == ["TOPW"]

    def test_a_fill_source_stores_s_bars_in_its_window_and_a_plain_one_does_not(self) -> None:
        days = [date(2020, 4, 14), date(2020, 4, 15)]
        asof_seen: list[date | None] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            asof_seen.append(asof)
            return {"feed": "sip", "bars": {"TOPW": [_row(d, 7.0) for d in days]}}

        resolver = self._resolver(first_sessions={self.N: date(2020, 1, 15)})
        fill = AlpacaPriceSource(
            resolver, fetch_bars=fetch, settings=_settings(), fill_handovers=True
        )
        bars = fill.bars([self.S], days[0], days[-1])
        assert [(b.security_id, b.session) for b in bars] == [(self.S, d) for d in days]
        assert [b.known_at for b in bars] == [bar_known_at(d) for d in days]
        assert asof_seen[0] is not None  # S's own asof request
        plain = AlpacaPriceSource(resolver, fetch_bars=fetch, settings=_settings())
        assert plain.bars([self.S], days[0], days[-1]) == []
        led = plain.bars([self.N], days[0], days[-1])  # the new issuer's lead
        assert {b.security_id for b in led} == {self.N}

    def test_b_a_successor_of_s_inside_its_span_keeps_it_whole(self) -> None:
        successor = "0000000011@2020-03-02"
        resolver = self._resolver(
            listings=[
                _listing(self.S, "TOPW", self.START),
                _listing(successor, "TOPW", date(2020, 3, 2)),
                _listing(self.N, "TOPW", self.D),
            ]
        )
        assert resolver.handovers(self.S) == ()
        assert resolver.fill_resolve("TOPW", date(2020, 4, 15)) == successor

    def _alpaca(self, *, asof_known: bool) -> Any:
        days = [date(2020, 4, 14), date(2020, 4, 15)]

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            if asof is not None and not asof_known:
                return {"feed": "sip", "bars": {}}
            close = 7.0 if asof is not None else 99.0  # S's own, or today's holder N's
            return {"feed": "sip", "bars": {"TOPW": [_row(d, close) for d in days]}}

        return days, fetch

    def test_a_fill_never_lands_todays_holders_fallback_rows_on_s(self) -> None:
        days, fetch = self._alpaca(asof_known=False)
        resolver = self._resolver(first_sessions={self.N: date(2020, 1, 15)})
        fill = AlpacaPriceSource(
            resolver, fetch_bars=fetch, settings=_settings(), fill_handovers=True
        )
        assert fill.bars([self.S], days[0], days[-1]) == []
        assert fill.last_asof_fallbacks == ("TOPW",)

    def test_a_fill_lands_the_new_issuers_lead_rows_on_it(self) -> None:
        days, fetch = self._alpaca(asof_known=True)
        resolver = self._resolver(first_sessions={self.N: date(2020, 1, 15)})
        fill = AlpacaPriceSource(
            resolver, fetch_bars=fetch, settings=_settings(), fill_handovers=True
        )
        led = fill.bars([self.N], days[0], days[-1])
        assert [(b.security_id, b.close) for b in led] == [(self.N, 99.0)] * 2
        both = fill.bars([self.S, self.N], days[0], days[-1])
        assert {(b.security_id, b.close) for b in both} == {(self.S, 7.0)}  # S's own first

    def test_a_clipped_lead_refused_by_a_third_span_counts_once(self) -> None:
        third = "0000000033"
        resolver = self._resolver(
            listings=[
                _listing(self.S, "TOPW", self.START),
                _listing(third, "TOPW", date(2020, 5, 1), "Warrants"),
                _listing(self.N, "TOPW", self.D),
            ],
            first_sessions={self.N: date(2020, 1, 15)},
        )
        assert (resolver.report.first_span_clipped, resolver.report.first_span_refused) == (0, 1)

    def test_last_bar_needs_the_configured_window(self) -> None:
        with pytest.raises(ValueError, match="handover_sessions"):
            ListingResolver([], last_bar=lambda sid, start, before: None)


class TestFilenameListingBackfill:
    """#1597 (spec "Amendment 2026-10-12 (#1597)", plan T184f), the Resolution
    line's last two clauses: no other security's resolution changes on any
    session except the counted `filename_disputes`, and a colliding prefix (a
    span whose `asof` payload runs past its end) is listed in
    `filename_collisions` and stores nothing."""

    OLD = "0000000001"  # the delister whose 10-K's instance prefix read its ticker
    SUCCESSOR = "0000000002"  # the company that holds the ticker today

    def test_a_filing_name_row_changes_no_resolution_on_its_own(self) -> None:
        # A delister's own span: every session the merge base resolved
        # elsewhere or to nobody stays, and the span's own sessions were
        # nobody's before it, so nothing is lost to it.
        listings = [
            _listing("SEC_KEEP", "KEEP", START),
            _filing_name(self.OLD, "KEG", START),
            _filing_name(self.OLD, "KEG", date(2018, 1, 1)),  # the span runs on
        ]
        resolver = ListingResolver(listings)
        assert resolver.report.filename_disputes == 0
        assert resolver.resolve("KEG", date(2017, 6, 5)) == self.OLD
        assert "0 sessions another security lost" in resolver.report.summary()

    def test_a_claim_of_a_filing_name_row_counts_the_holders_lost_sessions(self) -> None:
        # A wrong prefix that is another company's live symbol: the claimant's
        # `filing_name` span shadows the holder (a rule-6 disputed claim), so
        # the holder loses every session from the claimant's start to the
        # run's day, and `filename_disputes` counts exactly those.
        listings = [
            _listing(MGEE, "MGEE", date(2019, 8, 7), "Common Stock, $1 Par Value"),
            _filing_name(MGE, "MGEE", date(2026, 2, 27), "Common Stock, $1 Par Value"),
        ]
        resolver = ListingResolver(listings, _evidence(UNPROVEN_FACTS))
        assert resolver.resolve("MGEE", date(2026, 2, 26)) == MGEE
        assert resolver.resolve("MGEE", RUN_DAY) is None
        assert resolver.report.disputed_spans == 1
        lost = len(list(_sessions(date(2026, 2, 27), RUN_DAY)))  # to the run's day
        assert resolver.report.filename_disputes == lost
        assert (
            f"{lost} sessions another security lost to a filing_name span"
            in resolver.report.summary()
        )
        # The store passes a generator (`repair.store_resolver`), and the
        # dispute diff re-reads the rows: the count must survive one.
        once = ListingResolver(iter(listings), _evidence(UNPROVEN_FACTS))
        assert once.report.filename_disputes == lost
        # The count is the clause itself: every session whose owner moved to
        # another security's loss, no other.
        base = ListingResolver(
            [row for row in listings if row.get("provenance") != "filing_name"],
            _evidence(UNPROVEN_FACTS),
        )
        changed = sum(
            base._owner("MGEE", day) is not None
            and resolver._owner("MGEE", day) != base._owner("MGEE", day)
            for day in _sessions(date(2019, 8, 7), RUN_DAY)
        )
        assert changed == resolver.report.filename_disputes

    def test_the_same_listings_without_the_filing_name_rows_count_nothing(self) -> None:
        listings = [_listing(MGEE, "MGEE", date(2019, 8, 7), "Common Stock, $1 Par Value")]
        assert ListingResolver(listings, _evidence(MGEE_FACTS)).report.filename_disputes == 0

    def _filing_name_source(
        self,
        listings: list[dict[str, object]],
        rows: Mapping[date, Mapping[str, Any]],
        *,
        run_day: date,
    ) -> tuple[AlpacaPriceSource, list[tuple[date, date | None]]]:
        """A source over a resolver run on `run_day`, a fake Alpaca serving
        `rows` (session -> extra row fields: a trade, or `{"v": 0, "n": 0}`
        for #104's zero-volume padding) on every request, and every
        request's `(start, asof)`, so a test can count the collision probes
        the run makes."""
        seen: list[tuple[date, date | None]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            seen.append((start, asof))
            served = [
                dict(_row(d, 11.0), **fields)
                for d, fields in sorted(rows.items())
                if start <= d <= end
            ]
            return {"feed": "sip", "bars": {"KEG": served}}

        resolver = ListingResolver(listings, _evidence([], as_of=run_day))
        return AlpacaPriceSource(resolver, fetch_bars=fetch, settings=_settings()), seen

    def test_a_colliding_span_stores_nothing_in_any_month(self) -> None:
        # The BLOCKER (#1597): the backfill asks one month at a time, so a
        # month before the span's end holds no bar past it. The verdict is
        # read once per span per run, from the sessions after the end, so
        # every month that touches the span stores nothing for it.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),  # a later row: the span ends there
            _listing(self.SUCCESSOR, "KEG", date(2018, 3, 1)),
        ]
        end = date(2017, 7, 3)
        served = {date(2016, 6, 7): {}, _nth_session_after(end, 6): {}}  # its own; then the other's
        source, seen = self._filing_name_source(listings, served, run_day=RUN_DAY)
        stored: list[tuple[str, date, float]] = []
        listed: list[tuple[str, ...]] = []
        for first, last in _months(date(2016, 6, 1), date(2017, 8, 31)):
            stored += [
                (b.security_id, b.session, b.close) for b in source.bars([self.OLD], first, last)
            ]
            listed.append(source.last_filename_collisions)
        assert stored == []  # nothing in any month
        assert listed[0] == (f"{self.OLD}:KEG",)  # counted once, on the first month's row
        assert all(call == () for call in listed[1:])
        probes = [call for call in seen if call[0] == _nth_session_after(end, 1)]
        assert len(probes) == 1  # one probe fetch for the span, not one per month
        assert probes[0][1] == START + timedelta(days=7)  # asked at the span's own asof day

    def test_a_clean_span_stores_normally_month_by_month_with_one_probe(self) -> None:
        # No bar past the window after the end: every month stores its rows,
        # nothing is listed, and the probe is read once for the whole run.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
        ]
        end = date(2017, 7, 3)
        source, seen = self._filing_name_source(
            listings,
            {date(2016, 6, 7): {}, date(2017, 6, 6): {}, _nth_session_after(end, 5): {}},
            run_day=RUN_DAY,
        )
        stored = []
        for first, last in _months(date(2016, 6, 1), date(2017, 8, 31)):
            stored += [b.session for b in source.bars([self.OLD], first, last)]
            assert source.last_filename_collisions == ()
        assert date(2016, 6, 7) in stored and date(2017, 6, 6) in stored
        assert len([call for call in seen if call[0] == _nth_session_after(end, 1)]) == 1

    def test_bars_up_to_the_transfer_window_after_the_end_are_no_collision(self) -> None:
        # A wrong prefix is proven by a bar more than
        # `master.transfer_window_sessions` sessions after the span's end;
        # a bar on the window-th one (the 5th session after it here) is a
        # stopped line, and #104's zero-volume padding is no trade at all.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
        ]
        end = date(2017, 7, 3)
        inside = _nth_session_after(end, 5)  # exactly `transfer_window_sessions`
        source, _ = self._filing_name_source(
            listings,
            {date(2016, 6, 7): {}, inside: {}, _nth_session_after(end, 9): {"v": 0, "n": 0}},
            run_day=RUN_DAY,
        )
        bars = source.bars([self.OLD], date(2016, 6, 6), date(2017, 8, 2))
        assert [(b.session, b.close) for b in bars] == [(date(2016, 6, 7), 11.0)]
        assert source.last_filename_collisions == ()

    def test_a_bar_on_the_window_plus_first_session_after_the_end_collides(self) -> None:
        # The rule's threshold: the (window + 1)-th session after the span's
        # end already holds another company's bar.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
        ]
        end = date(2017, 7, 3)
        outside = _nth_session_after(end, 6)
        source, _ = self._filing_name_source(
            listings, {date(2016, 6, 7): {}, outside: {}}, run_day=RUN_DAY
        )
        assert source.bars([self.OLD], date(2016, 6, 6), date(2017, 8, 2)) == []
        assert source.last_filename_collisions == (f"{self.OLD}:KEG",)

    def test_two_colliding_tickers_on_one_symbol_each_keep_their_label(self) -> None:
        # #1653: two master tickers of one security can share Alpaca's symbol
        # `KEG`; the second used to overwrite the first in the plan, so the
        # run row listed one of two colliding spans. The resolver folds such
        # spellings itself today, so a resolver that hands both out stands in.
        class Spelled(ListingResolver):
            def symbols(self, *args: Any, **kwargs: Any) -> list[str]:
                return ["KEG", "KEG*"]

            def filing_name_spans(self, security_id: str, ticker: str) -> tuple[TickerSpan, ...]:
                return tuple(
                    dataclasses.replace(span, ticker=ticker)
                    for span in super().filing_name_spans(security_id, "KEG")
                )

            def asof(self, security_id: str, ticker: str, offset_days: int) -> date | None:
                return super().asof(security_id, "KEG", offset_days)

            def since(self, security_id: str, ticker: str) -> date | None:
                return super().since(security_id, "KEG")

        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
        ]
        served = {date(2016, 6, 7): {}, _nth_session_after(date(2017, 7, 3), 6): {}}

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            rows = [
                dict(_row(d, 11.0), **f) for d, f in sorted(served.items()) if start <= d <= end
            ]
            return {"feed": "sip", "bars": {"KEG": rows}}

        resolver = Spelled(listings, _evidence([], as_of=RUN_DAY))
        source = AlpacaPriceSource(resolver, fetch_bars=fetch, settings=_settings())
        assert source.bars([self.OLD], date(2016, 6, 6), date(2017, 8, 2)) == []
        assert sorted(source.last_filename_collisions) == [
            f"{self.OLD}:KEG",
            f"{self.OLD}:KEG*",
        ]

    def test_the_collision_probe_is_bounded_to_the_window_plus_a_margin(self) -> None:
        # #1653: the probe asks the sessions after the span's end through
        # `transfer_window_sessions + 1 + collision_probe_margin_sessions`,
        # not on to the run's day; a bar just inside collides, one just
        # outside is never fetched.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
        ]
        end = date(2017, 7, 3)
        reach = 5 + 1 + 10  # _settings() defaults: window 5, margin 10
        for n, expected in ((reach, (f"{self.OLD}:KEG",)), (reach + 1, ())):
            source, seen = self._filing_name_source(
                listings, {date(2016, 6, 7): {}, _nth_session_after(end, n): {}}, run_day=RUN_DAY
            )
            source.bars([self.OLD], date(2016, 6, 6), date(2016, 6, 30))
            assert source.last_filename_collisions == expected
            assert len([c for c in seen if c[0] == _nth_session_after(end, 1)]) == 1

    def test_a_collision_drops_only_its_own_span(self) -> None:
        # The colliding span's own rows (inside its span, dated before the
        # successor's) are stored for no one, while the successor keeps the
        # rows its own span covers: nothing is stored for the colliding span,
        # only the span.
        listings = [
            _filing_name(self.OLD, "KEG", START),
            _listing(self.OLD, "N/A", date(2017, 7, 3)),
            _listing(self.SUCCESSOR, "KEG", date(2018, 3, 1)),
        ]
        served = {
            date(2016, 6, 7): {},
            _nth_session_after(date(2017, 7, 3), 6): {},
            date(2019, 6, 3): {},
        }
        source, _ = self._filing_name_source(listings, served, run_day=RUN_DAY)
        bars = source.bars([self.OLD, self.SUCCESSOR], date(2016, 6, 6), date(2019, 6, 4))
        assert [(b.security_id, b.session) for b in bars] == [(self.SUCCESSOR, date(2019, 6, 3))]
        assert source.last_filename_collisions == (f"{self.OLD}:KEG",)

    def test_a_rename_counts_the_sessions_of_both_its_tickers(self) -> None:
        # A rename whose old ticker a `filing_name` span takes loses the old
        # ticker's sessions to the span (or its shadow) and the new ticker's
        # lead sessions to nobody: both tickers' sessions are counted.
        renamer = self.OLD
        listings = [
            _listing(renamer, "OLDT", START, "Common Stock"),
            _listing(renamer, "NEWT", date(2019, 6, 3), "Common Stock"),
            _filing_name(self.SUCCESSOR, "OLDT", date(2018, 3, 1), "Common Stock"),
        ]
        resolver = ListingResolver(
            listings,
            _evidence([_shares(renamer, date(2018, 2, 20), 12345, date(2018, 3, 1))]),
            rename_lead_days=45,
        )
        base = ListingResolver(
            [row for row in listings if row.get("provenance") != "filing_name"],
            _evidence([_shares(renamer, date(2018, 2, 20), 12345, date(2018, 3, 1))]),
            rename_lead_days=45,
        )

        def lost(ticker: str) -> int:
            return sum(
                base._owner(ticker, day) is not None
                and resolver._owner(ticker, day) != base._owner(ticker, day)
                for day in _sessions(START, RUN_DAY)
            )

        assert lost("OLDT") > 0 and lost("NEWT") > 0  # the new ticker's lead is refused too
        assert resolver.report.filename_disputes == lost("OLDT") + lost("NEWT")


def _sessions(first: date, last: date) -> Iterator[date]:
    """Every XNYS session in `[first, last]`, for a whole-resolution diff."""
    day = first if is_session(first) else next_session(first)
    while day <= last:
        yield day
        day = next_session(day)


def _nth_session_after(end: date, n: int) -> date:
    """The `n`-th XNYS session strictly after `end` (#1597: `n = 1` is the
    session after a span's exclusive end, so a bar on the
    `transfer_window_sessions + 1`-th one collides)."""
    day = next_session(end)
    for _ in range(n - 1):
        day = next_session(day)
    return day


def _months(first: date, last: date) -> Iterator[tuple[date, date]]:
    """Every month's `[first day, last day]` chunk covering `[first, last]`
    (#1597: how `backfill._price_chunk` asks a source, one month at a time)."""
    day = date(first.year, first.month, 1)
    while day <= last:
        after = date(day.year + (day.month == 12), day.month % 12 + 1, 1)
        month_end = after - timedelta(days=1)
        yield max(first, day), min(last, month_end)
        day = after


def _change(security_id: str, old: str, new: str, process_date: date) -> dict[str, object]:
    """A stored `symbol_changes` row as `store.asof.symbol_changes_as_of`
    returns it (the columns the resolver reads)."""
    return {
        "security_id": security_id,
        "old_symbol": old,
        "new_symbol": new,
        "process_date": process_date,
    }


class TestSymbolChangesBoundSpans:
    """#1696 (#1682 lever E2): a stored name change bounds the old and new
    symbols' spans when the listing rows lag it."""

    PKI = "0000031791"  # PerkinElmer -> Revvity: no listing row names RVTY
    CHK = "0000895126"  # Chesapeake -> Expand Energy: EXE's first cover page 19 months on
    TITLE = "Common Stock"
    RENAME = date(2023, 5, 16)

    def _pki(self) -> list[dict[str, object]]:
        return [_listing(self.PKI, "PKI", date(2019, 8, 6), self.TITLE)]

    def test_the_change_ends_the_old_span_and_starts_the_new_one(self) -> None:
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        resolver = ListingResolver(self._pki(), symbol_changes=[change])
        before = date(2023, 5, 15)
        assert resolver.resolve("PKI", before) == self.PKI
        assert resolver.resolve("RVTY", before) is None
        for day in (self.RENAME, date(2024, 6, 3), date(2026, 9, 30)):
            assert resolver.resolve("PKI", day) is None
            assert resolver.resolve("RVTY", day) == self.PKI
            assert resolver.holds(self.PKI, day)
        assert resolver.symbols(self.PKI, date(2023, 5, 1), date(2023, 5, 31)) == ["PKI", "RVTY"]
        assert resolver.report.symbol_changes_followed == 1
        assert resolver.report.symbol_changes_unmatched == 0

    def test_without_the_change_the_old_span_runs_on(self) -> None:
        resolver = ListingResolver(self._pki())
        assert resolver.resolve("PKI", date(2024, 6, 3)) == self.PKI
        assert resolver.resolve("RVTY", date(2024, 6, 3)) is None

    def test_the_new_symbols_bars_land_from_the_change(self) -> None:
        # Alpaca serves PKI nothing after the change and RVTY from it on.
        days = [date(2023, 5, 12), date(2023, 5, 15), self.RENAME, date(2023, 5, 17)]
        payload = {
            "feed": "sip",
            "bars": {
                "PKI": [_row(d, 120.0) for d in days[:2]],
                "RVTY": [_row(d, 120.0) for d in days],  # Alpaca's copied history too
            },
        }
        followed = ListingResolver(
            self._pki(), symbol_changes=[_change(self.PKI, "PKI", "RVTY", self.RENAME)]
        )
        parsed = parse_bars(payload, followed.resolve, followed.lead)
        assert [b.session for b in parsed.bars if b.security_id == self.PKI] == days
        assert all(b.known_at == bar_known_at(b.session) for b in parsed.bars)
        plain = ListingResolver(self._pki())
        parsed = parse_bars(payload, plain.resolve, plain.lead)
        assert [b.session for b in parsed.bars] == days[:2]  # the hole the census found

    def test_a_lagging_cover_page_joins_the_span_the_change_starts(self) -> None:
        listings = [
            _listing(self.CHK, "CHK", date(2021, 3, 1), self.TITLE),
            _listing(self.CHK, "CHK", date(2025, 2, 18), self.TITLE),  # a late 10-K's old ticker
            _listing(self.CHK, "EXE", date(2026, 4, 28), self.TITLE),
        ]
        change = _change(self.CHK, "CHK", "EXE", date(2024, 10, 1))
        resolver = ListingResolver(listings, rename_lead_days=400, symbol_changes=[change])
        for day in (date(2024, 10, 1), date(2025, 2, 18), date(2025, 3, 21), date(2026, 5, 1)):
            assert resolver.resolve("EXE", day) == self.CHK
            assert resolver.resolve("CHK", day) is None
        assert resolver.resolve("CHK", date(2024, 9, 30)) == self.CHK
        # Without it the lead reaches back 400 days from the cover page only.
        plain = ListingResolver(listings, rename_lead_days=400)
        assert plain.resolve("EXE", date(2025, 3, 21)) is None
        assert plain.lead("EXE", date(2025, 3, 21)) is None
        assert plain.resolve("CHK", date(2025, 3, 21)) == self.CHK

    def test_a_later_return_to_the_old_ticker_is_kept(self) -> None:
        # Fiserv: FISV -> FI on 2023-06-07, back to FISV in 2026.
        fiserv = "0000798354"
        listings = [
            _listing(fiserv, "FISV", date(2019, 7, 26), self.TITLE),
            _listing(fiserv, "FI", date(2023, 7, 27), self.TITLE),
            _listing(fiserv, "FISV", date(2026, 2, 19), self.TITLE),
        ]
        change = _change(fiserv, "FISV", "FI", date(2023, 6, 7))
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.resolve("FI", date(2023, 6, 7)) == fiserv
        assert resolver.resolve("FISV", date(2023, 6, 7)) is None
        assert resolver.resolve("FI", date(2026, 2, 18)) == fiserv
        assert resolver.resolve("FISV", date(2026, 2, 19)) == fiserv
        assert resolver.resolve("FI", date(2026, 2, 19)) is None

    def test_a_cusip_change_bounds_nothing(self) -> None:
        listings = self._pki()
        same = _change(self.PKI, "PKI", "PKI", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[same])
        assert resolver.resolve("PKI", date(2024, 6, 3)) == self.PKI
        assert resolver.report.symbol_changes_followed == 0
        assert resolver.report.symbol_changes_unmatched == 0

    def test_a_change_the_listings_already_show_needs_nothing(self) -> None:
        listings = [
            _listing(self.PKI, "PKI", date(2019, 8, 6), self.TITLE),
            _listing(self.PKI, "RVTY", date(2023, 5, 10), self.TITLE),  # the cover page leads
        ]
        on_day = [*self._pki(), _listing(self.PKI, "RVTY", self.RENAME, self.TITLE)]
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        for rows in (listings, on_day):
            resolver = ListingResolver(rows, symbol_changes=[change])
            plain = ListingResolver(rows)
            for day in _sessions(date(2023, 5, 1), date(2023, 6, 30)):
                for ticker in ("PKI", "RVTY"):
                    assert resolver.resolve(ticker, day) == plain.resolve(ticker, day)
            assert resolver.report.symbol_changes_followed == 0
            assert resolver.report.symbol_changes_unmatched == 0

    def test_a_change_matching_no_listing_is_counted_and_never_followed(self) -> None:
        other = "0000000099"
        changes = [
            _change(self.PKI, "ABC", "RVTY", self.RENAME),  # the listings never say ABC
            _change(self.PKI, "PKI", "RVTY", date(2019, 1, 2)),  # before any row
            _change(other, "XYZ", "NEW", self.RENAME),  # no listing row at all
        ]
        resolver = ListingResolver(self._pki(), symbol_changes=changes)
        assert resolver.resolve("PKI", date(2024, 6, 3)) == self.PKI
        assert resolver.resolve("RVTY", date(2024, 6, 3)) is None
        assert resolver.resolve("NEW", date(2024, 6, 3)) is None
        assert resolver.report.symbol_changes_followed == 0
        assert resolver.report.symbol_changes_unmatched == 3
        assert "3 matching no listing" in resolver.report.summary()

    def test_a_non_equity_row_before_the_change_is_no_match(self) -> None:
        listings = [_listing(self.PKI, "PKI", date(2019, 8, 6), "5.0% Notes due 2029")]
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.resolve("RVTY", date(2024, 6, 3)) is None
        assert resolver.report.symbol_changes_unmatched == 1

    def test_a_change_taking_another_companys_live_ticker_is_refused(self) -> None:
        # Another company still holds RVTY by its listings when the change
        # lands: following it would take that company's sessions (and contest
        # its span), so the change is refused and the listings stand.
        holder = "0000000077"
        listings = [*self._pki(), _listing(holder, "RVTY", date(2020, 1, 2), self.TITLE)]
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.resolve("RVTY", date(2023, 5, 15)) == holder
        assert resolver.resolve("RVTY", self.RENAME) == holder
        assert resolver.resolve("PKI", self.RENAME) == self.PKI

    def test_a_change_the_rules_then_deny_is_refused_and_the_listings_stand(self) -> None:
        # Another company lists RVTY on the change's day (a rule-4 tie): the
        # followed change would leave PKI's bars to no one from that day on,
        # so it is refused and the resolver is the listings' alone.
        other = "0000000077"
        listings = [*self._pki(), _listing(other, "RVTY", self.RENAME, self.TITLE)]
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[change])
        plain = ListingResolver(listings)
        for day in _sessions(date(2023, 5, 1), date(2023, 7, 31)):
            for ticker in ("PKI", "RVTY"):
                assert resolver.resolve(ticker, day) == plain.resolve(ticker, day)
            assert resolver.holds(self.PKI, day) == plain.holds(self.PKI, day)
        assert resolver.resolve("PKI", date(2023, 6, 1)) == self.PKI
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.report.symbol_changes_followed == 0
        assert "1 refused" in resolver.report.summary()

    def test_a_change_taking_a_sibling_classs_ticker_is_refused(self) -> None:
        # quant-auditor on #1706: MSW -> PMA stored on the bare CIK while its
        # Class A id already lists PMA; following it handed the class id's
        # PMA sessions to the bare id.
        bare, klass = "0001956166", "0001956166:class-a-ordinary-shares"
        listings = [
            _listing(bare, "MSW", date(2025, 1, 2), "Ordinary shares"),
            _listing(klass, "PMA", date(2026, 8, 14), "Class A ordinary shares"),
        ]
        change = _change(bare, "MSW", "PMA", date(2026, 7, 9))
        resolver = ListingResolver(listings, symbol_changes=[change])
        plain = ListingResolver(listings)
        for day in _sessions(date(2026, 7, 1), date(2026, 10, 9)):
            # #3471: the refused change still ends MSW on the bare id, which
            # trades as PMA up to the class id's PMA row.
            window = date(2026, 7, 9) <= day < date(2026, 8, 14)
            assert resolver.resolve("PMA", day) == (bare if window else plain.resolve("PMA", day))
            expected = plain.resolve("MSW", day) if day < date(2026, 7, 9) else None
            assert resolver.resolve("MSW", day) == expected
        assert resolver.resolve("PMA", date(2026, 9, 1)) == klass
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.report.symbol_changes_ended == 1
        assert resolver.report.symbol_changes_followed == 0

    def test_a_sibling_refused_change_ends_the_old_ticker_on_its_day(self) -> None:
        # #3471, Cartesian Growth -> AlTi Global (CIK 1838615): GLBL -> ALTI on
        # 2023-01-04 on the bare id while its Class A id lists ALTI from
        # 2023-04-17. The change is refused (the class id keeps ALTI), and the
        # bare id's GLBL span ends on the change's day, so a later reuser's GLBL
        # bars (2024-09-17 on) never resolve to it. Up to the class id's ALTI
        # row the bare id trades as ALTI (the window the change follows).
        bare, klass = "0001838615", "0001838615:class-a-common-stock"
        listings = [
            _listing(bare, "GLBL", date(2022, 3, 17), "Class A ordinary shares"),
            _listing(f"{bare}:warrants", "GLBLW", date(2022, 3, 17), "Warrants"),
            _listing(klass, "ALTI", date(2023, 4, 17), "Class A Common stock"),
        ]
        change = _change(bare, "GLBL", "ALTI", date(2023, 1, 4))
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.report.symbol_changes_ended == 1
        assert "1 of them ending the old ticker" in resolver.report.summary()
        assert resolver.resolve("GLBL", date(2023, 1, 3)) == bare
        for day in (date(2023, 1, 4), date(2023, 5, 1), date(2024, 9, 17), date(2026, 11, 13)):
            assert resolver.resolve("GLBL", day) is None
            assert resolver.fill_resolve("GLBL", day) is None
        for day in (date(2023, 1, 4), date(2023, 4, 14)):
            assert resolver.resolve("ALTI", day) == bare
            assert resolver.holds(bare, day) and not resolver.holds(klass, day)
        for day in (date(2023, 4, 17), date(2024, 9, 17), date(2026, 11, 13)):
            assert resolver.resolve("ALTI", day) == klass
            assert resolver.holds(klass, day) and not resolver.holds(bare, day)
        assert resolver.symbols(bare, date(2024, 9, 1), date(2024, 10, 1)) == []

    def test_the_window_before_the_siblings_row_follows_the_change(self) -> None:
        # #3471 cross-check, Fortress Value -> MP Materials (CIK 1801368):
        # FVAC -> MP on 2020-11-18 on the bare id, MP's common-stock class id
        # listed from 2021-03-22. MP's first months are the bare id's under MP,
        # never nobody's; from the class id's row on, MP is the class id's.
        bare, klass = "0001801368", "0001801368:common-stock"
        listings = [
            _listing(bare, "FVAC", date(2020, 6, 9), "Class A common stock"),
            _listing(klass, "MP", date(2021, 3, 22), "Common Stock"),
        ]
        change = _change(bare, "FVAC", "MP", date(2020, 11, 18))
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.report.symbol_changes_ended == 1
        assert resolver.resolve("FVAC", date(2020, 11, 17)) == bare
        for day in _sessions(date(2020, 11, 18), date(2021, 3, 19)):
            assert resolver.resolve("MP", day) == bare
            assert resolver.resolve("FVAC", day) is None
        for day in (date(2021, 3, 22), date(2026, 10, 9)):
            assert resolver.resolve("MP", day) == klass
            assert not resolver.holds(bare, day)
        assert resolver.symbols(bare, date(2020, 11, 1), date(2021, 4, 30)) == ["FVAC", "MP"]

    def test_no_window_where_another_issuer_lists_the_new_ticker(self) -> None:
        # The window never takes another company's sessions of the new ticker.
        bare, klass, other = "0001801368", "0001801368:common-stock", "0000000077"
        listings = [
            _listing(bare, "FVAC", date(2020, 6, 9), "Class A common stock"),
            _listing(other, "MP", date(2015, 1, 2), "Common Stock"),
            _listing(klass, "MP", date(2021, 3, 22), "Common Stock"),
        ]
        change = _change(bare, "FVAC", "MP", date(2020, 11, 18))
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.resolve("MP", date(2020, 12, 1)) == other
        assert resolver.resolve("FVAC", date(2020, 12, 1)) is None
        # An older holder that had left the ticker (VivoPower's VIVO window,
        # Meridian's VIVO long gone) blocks nothing.
        moved = [*listings, _listing(other, "MPX", date(2019, 1, 2), "Common Stock")]
        resolver = ListingResolver(moved, symbol_changes=[change])
        assert resolver.resolve("MP", date(2020, 12, 1)) == bare

    def test_a_refusal_with_no_sibling_listing_the_new_ticker_keeps_the_old_span(self) -> None:
        # Only the sibling-class refusal ends the old ticker: a change refused
        # because another company holds the new ticker leaves the listings.
        holder = "0000000077"
        listings = [
            _listing(self.PKI, "PKI", date(2019, 8, 6), self.TITLE),
            _listing(holder, "RVTY", date(2020, 1, 2), self.TITLE),
        ]
        change = _change(self.PKI, "PKI", "RVTY", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.report.symbol_changes_refused == 1
        assert resolver.report.symbol_changes_ended == 0
        assert resolver.resolve("PKI", date(2024, 6, 3)) == self.PKI

    def test_the_match_reads_the_last_equity_row(self) -> None:
        # A non-equity row after the common's (code-review on #1706) is no
        # reason to call the change unmatched.
        listings = [
            _listing(self.CHK, "CHK", date(2021, 3, 1), self.TITLE),
            _listing(self.CHK, "CHKEW", date(2023, 8, 1), "Warrants"),
        ]
        change = _change(self.CHK, "CHK", "EXE", date(2024, 10, 1))
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.report.symbol_changes_followed == 1
        assert resolver.report.symbol_changes_unmatched == 0
        for day in (date(2024, 10, 1), date(2026, 1, 5)):
            assert resolver.resolve("EXE", day) == self.CHK

    def test_the_symbol_is_read_in_alpacas_form(self) -> None:
        listings = [
            _listing(self.PKI, "PKI", date(2019, 8, 6), self.TITLE),
            _listing(self.PKI, "RVT-B", date(2023, 8, 1), self.TITLE),
        ]
        change = _change(self.PKI, "PKI", "RVT.B", self.RENAME)
        resolver = ListingResolver(listings, symbol_changes=[change])
        assert resolver.resolve("RVT.B", self.RENAME) == self.PKI
        spans = [s for s in resolver._by_security[self.PKI] if s.ticker == "RVT.B"]
        assert [(s.start, s.end) for s in spans] == [(self.RENAME, None)]  # one span


class TestContestIsTimeAware:
    """#1696 (#1682 E2, PARA): a later rename into a ticker contests only a
    span still live when the renamer's span starts."""

    PARAMOUNT = "0000813828:class-b-common-stock"
    BANZAI = "0001826011:class-a-common-stock"
    TITLE = "Class B Common Stock"

    def _listings(self, end: date | None = date(2025, 8, 17)) -> list[dict[str, object]]:
        rows = [
            _listing(self.PARAMOUNT, "VIAC", date(2020, 2, 20), self.TITLE),
            _listing(self.PARAMOUNT, "PARA", date(2022, 5, 3), self.TITLE),
            _listing(self.BANZAI, "BNZI", date(2024, 4, 1), "Class A common stock"),
            _listing(self.BANZAI, "PARA", date(2026, 8, 7), "Class A common stock"),
        ]
        if end is not None:  # Paramount's PARA span ends (the 2025 delisting)
            rows.append(_listing(self.PARAMOUNT, "N/A", end, self.TITLE))
        return rows

    def test_an_ended_span_is_not_contested_by_a_later_rename(self) -> None:
        resolver = ListingResolver(self._listings())
        assert resolver.contested_spans == ()
        assert resolver.resolve("PARA", date(2023, 6, 1)) == self.PARAMOUNT
        assert resolver.resolve("PARA", date(2025, 9, 2)) is None  # between the two
        assert resolver.resolve("PARA", date(2026, 9, 1)) == self.BANZAI
        assert resolver.renamed_after(self.PARAMOUNT, "PARA")
        assert not resolver.renamed_after(self.BANZAI, "PARA")
        assert resolver.asof(self.PARAMOUNT, "PARA", 7) == date(2022, 5, 10)

    def test_a_span_live_at_the_rename_stays_contested(self) -> None:
        resolver = ListingResolver(self._listings(end=None))
        [span] = resolver.contested_spans
        assert (span.security_id, span.ticker) == (self.PARAMOUNT, "PARA")
        assert resolver.resolve("PARA", date(2023, 6, 1)) is None

    def test_a_span_ending_after_the_rename_starts_stays_contested(self) -> None:
        resolver = ListingResolver(self._listings(end=date(2026, 9, 1)))
        assert len(resolver.contested_spans) == 1
        assert resolver.resolve("PARA", date(2023, 6, 1)) is None

    def test_a_freed_span_takes_no_corporate_action(self) -> None:
        # quant-auditor on #1706: actions are fetched without asof, so a
        # renamer's own actions may come back under PARA on Paramount's
        # dates; Paramount's PARA span takes none, as while contested.
        resolver = ListingResolver(self._listings())
        day = date(2023, 6, 1)
        assert resolver.resolve_action("PARA", day) is None
        assert resolver.holds(self.PARAMOUNT, day)
        assert not resolver.holds(self.PARAMOUNT, day, actions=True)
        assert resolver.resolve_action("PARA", date(2026, 9, 1)) == self.BANZAI
        assert resolver.resolve_action("VIAC", date(2021, 6, 1)) == self.PARAMOUNT
        payload = {
            "cash_dividends": [
                {
                    "id": "div-1",
                    "symbol": "PARA",
                    "rate": 0.05,
                    "ex_date": "2023-06-14",
                    "process_date": "2023-06-14",
                    "record_date": "2023-06-14",
                    "payable_date": "2023-07-03",
                    "special": False,
                    "foreign": False,
                    "cusip": "92556H206",
                }
            ]
        }
        parsed = parse_corporate_actions(payload, resolver.resolve_action)
        assert parsed.actions == ()
        assert parsed.unresolved == (("PARA", date(2023, 6, 14)),)

    def test_a_span_cut_by_a_hand_over_is_judged_on_its_listed_end(self) -> None:
        # code-review on #1706: rule 8 cuts Paramount's open span after its
        # last bar; the span as listed is live when Banzai renames into PARA,
        # so it stays contested.
        resolver = ListingResolver(
            self._listings(end=None),
            last_bar=lambda sid, start, before: date(2025, 8, 6) if sid == self.PARAMOUNT else None,
            handover_sessions=5,
        )
        assert resolver.handovers(self.PARAMOUNT)
        assert len(resolver.contested_spans) == 1
        assert resolver.resolve("PARA", date(2023, 6, 1)) is None

    def test_the_rename_lead_and_the_change_now_reach_paramount(self) -> None:
        change = _change(self.PARAMOUNT, "VIAC", "PARA", date(2022, 2, 17))
        resolver = ListingResolver(self._listings(), rename_lead_days=400, symbol_changes=[change])
        assert resolver.report.symbol_changes_followed == 1
        assert resolver.report.symbol_changes_refused == 0
        assert resolver.resolve("PARA", date(2022, 2, 17)) == self.PARAMOUNT
        assert resolver.resolve("VIAC", date(2022, 2, 17)) is None


class TestARenameNeverCostsItsOwnSessions:
    """#1728 (#1696 follow-up): following a stored name change starts the new
    ticker's span on the change's day, which can put it *before* another
    security's span of that ticker (a lagging cover page of a stale holder)
    and so flip the latest-start rule against the renamed security's own
    cover-page span: Alight (WPF -> ALIT) and ContextLogic (WISH -> LOGC) lost
    every bar after their first cover page under the new ticker. A change
    only ever adds sessions to its own security, never takes its own away."""

    TITLE = "Class A Common Stock"
    ALIGHT, STALE = "0001809104", "0000000077"
    WISH, HOLDER = "0001822250", "0000000088"

    def _alight(self) -> list[dict[str, object]]:
        return [
            _listing(self.ALIGHT, "WPF", date(2020, 9, 1), self.TITLE),
            _listing(self.ALIGHT, "ALIT", date(2021, 11, 15), self.TITLE),
            _listing(self.STALE, "ALIT", date(2021, 9, 1), self.TITLE),
        ]

    def _logc(self) -> list[dict[str, object]]:
        return [
            _listing(self.WISH, "WISH", date(2020, 12, 10), self.TITLE),
            _listing(self.WISH, "LOGC", date(2024, 8, 8), self.TITLE),
            _listing(self.HOLDER, "LOGC", date(2024, 6, 3), self.TITLE),
        ]

    CASES: ClassVar[list[tuple[str, str, str, date, date]]] = [
        ("alight", "WPF", "ALIT", date(2021, 7, 6), date(2021, 11, 15)),
        ("logc", "WISH", "LOGC", date(2024, 5, 13), date(2024, 8, 8)),
    ]

    def _case(self, name: str) -> tuple[Any, ...]:
        _, old, new, day, cover = next(c for c in self.CASES if c[0] == name)
        if name == "alight":
            return self._alight(), self.ALIGHT, old, new, day, cover
        return self._logc(), self.WISH, old, new, day, cover

    @pytest.mark.parametrize("name", ["alight", "logc"])
    def test_the_bars_after_the_change_stay_with_their_security(self, name: str) -> None:
        listings, sid, old, new, day, cover = self._case(name)
        change = _change(sid, old, new, day)
        resolver = ListingResolver(listings, rename_lead_days=400, symbol_changes=[change])
        plain = ListingResolver(listings, rename_lead_days=400)
        for session in _sessions(cover, date(2026, 10, 15)):
            assert plain.holds(sid, session)  # the listings alone keep them
            assert resolver.holds(sid, session), session
            assert resolver.resolve(new, session) == plain.resolve(new, session)
        assert resolver.report.symbol_changes_refused == 1

    @pytest.mark.parametrize("name", ["alight", "logc"])
    def test_the_ingest_resolver_keeps_landing_new_bars_on_the_security(self, name: str) -> None:
        listings, sid, old, new, day, cover = self._case(name)
        resolver = ListingResolver(
            listings, rename_lead_days=400, symbol_changes=[_change(sid, old, new, day)]
        )
        days = [cover, next_session(cover), date(2026, 10, 15)]
        rows = [{**_row(d, 10.0), "t": f"{d.isoformat()}T12:00:00Z"} for d in days]  # any zone
        payload = {"feed": "sip", "bars": {new: rows}}
        parsed = parse_bars(payload, resolver.resolve, resolver.lead)
        assert [(b.security_id, b.session) for b in parsed.bars] == [(sid, d) for d in days]

    @pytest.mark.parametrize("name", ["alight", "logc"])
    def test_the_repair_dry_run_proposes_no_new_deletion(self, name: str) -> None:
        from tradepartner.repair import misattributed

        listings, sid, old, new, day, _ = self._case(name)
        keys = [(sid, s, 1) for s in _sessions(day, date(2026, 10, 15))]
        plain = ListingResolver(listings, rename_lead_days=400)
        resolver = ListingResolver(
            listings, rename_lead_days=400, symbol_changes=[_change(sid, old, new, day)]
        )
        assert misattributed(resolver, keys, []).bars == misattributed(plain, keys, []).bars

    def test_a_cover_page_trailing_the_change_past_the_lead_is_refused_as_before(self) -> None:
        # Pinned (#1728 review): own cover page 2023-03-01, rival 2022-06-01,
        # change 2021-07-06. The change is refused and the listings stand;
        # the sessions only the change would have given are forgone.
        listings = [
            _listing(self.ALIGHT, "WPF", date(2020, 9, 1), self.TITLE),
            _listing(self.ALIGHT, "ALIT", date(2023, 3, 1), self.TITLE),
            _listing(self.STALE, "ALIT", date(2022, 6, 1), self.TITLE),
        ]
        change = _change(self.ALIGHT, "WPF", "ALIT", date(2021, 7, 6))
        resolver = ListingResolver(listings, rename_lead_days=400, symbol_changes=[change])
        plain = ListingResolver(listings, rename_lead_days=400)
        assert resolver.report.symbol_changes_refused == 1
        for session in _sessions(date(2021, 7, 6), date(2024, 6, 3)):
            assert resolver.resolve("ALIT", session) == plain.resolve("ALIT", session)
            assert resolver.lead("ALIT", session) == plain.lead("ALIT", session)
            assert resolver.holds(self.ALIGHT, session) == plain.holds(self.ALIGHT, session)

    def test_the_change_check_reads_the_session_list_not_one_day_at_a_time(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # #3234: `_takes` walked every session from the change to the run's day
        # with `next_session` (~1M calendar calls per store resolver). It now
        # slices the session list once, with the same answer.
        from tradepartner.adapters import alpaca_prices

        listings = [_listing(self.ALIGHT, "WPF", date(2020, 9, 1), self.TITLE)]
        change = _change(self.ALIGHT, "WPF", "ALIT", date(2021, 7, 6))
        calls = 0
        real = alpaca_prices.next_session

        def counting(d: date) -> date:
            nonlocal calls
            calls += 1
            return real(d)

        monkeypatch.setattr(alpaca_prices, "next_session", counting)
        resolver = ListingResolver(listings, rename_lead_days=400, symbol_changes=[change])
        assert resolver.report.symbol_changes_followed == 1
        assert calls < 50  # the walk spans ~1,300 sessions to today

    def test_the_session_slice_matches_the_day_walk(self) -> None:
        from tradepartner.adapters.alpaca_prices import _sessions_through

        first, last = date(2021, 7, 3), date(2021, 9, 7)  # a weekend start, Labor Day
        walked = []
        d = first if is_session(first) else next_session(first)
        while d <= last:
            walked.append(d)
            d = next_session(d)
        assert list(_sessions_through(first, last)) == walked
        assert list(_sessions_through(last, first)) == []
        with pytest.raises(DateOutOfBounds):  # off the calendar raises, as the walk did
            _sessions_through(date(2099, 1, 5), date(2021, 9, 7))

    def test_a_clean_rename_is_still_followed(self) -> None:
        # No rival holds the ticker: the change is followed as in #1696.
        listings = [_listing(self.ALIGHT, "WPF", date(2020, 9, 1), self.TITLE)]
        resolver = ListingResolver(
            listings, symbol_changes=[_change(self.ALIGHT, "WPF", "ALIT", date(2021, 7, 6))]
        )
        assert resolver.report.symbol_changes_followed == 1
        assert resolver.report.symbol_changes_refused == 0
        assert resolver.resolve("ALIT", date(2021, 12, 1)) == self.ALIGHT


class TestSuccessorChains:
    """Rule 9 (#821, plan T187b): a chained successor's first span under the
    predecessor's ticker starts on the predecessor's span end."""

    _PRE = "0000000001"
    _POST = "0000000002"

    def _listings(self) -> list[dict[str, object]]:
        return [
            _listing(self._PRE, "CHNA", date(2019, 1, 8)),
            _listing(self._POST, "CHNA", date(2020, 2, 4)),
        ]

    @staticmethod
    def _last_bar(security_id: str, start: date, before: date) -> date | None:
        # The predecessor's last bar before the successor's listing row (2020-02-04);
        # rule 8 cuts its span to the next session (2020-01-06).
        return date(2020, 1, 3) if security_id == TestSuccessorChains._PRE else None

    def test_with_the_chain_the_successor_gets_the_hole_sessions(self) -> None:
        resolver = ListingResolver(
            self._listings(),
            last_bar=self._last_bar,
            handover_sessions=5,
            chains=((self._PRE, self._POST),),
        )
        # Rule 8 cut the predecessor at 2020-01-06; rule 9 starts the successor there.
        assert resolver.resolve("CHNA", date(2020, 1, 3)) == self._PRE
        assert resolver.resolve("CHNA", date(2020, 1, 6)) == self._POST
        assert resolver.resolve("CHNA", date(2020, 2, 3)) == self._POST
        assert resolver.chain_windows(self._POST) == (
            ChainWindow(self._POST, "CHNA", date(2020, 1, 6), date(2020, 2, 4)),
        )
        assert resolver.report.chain_early_starts == 1
        assert "1 chained spans started early" in resolver.report.summary()

    def test_without_the_chain_the_hole_resolves_to_nobody(self) -> None:
        resolver = ListingResolver(self._listings(), last_bar=self._last_bar, handover_sessions=5)
        assert resolver.resolve("CHNA", date(2020, 1, 6)) is None
        assert resolver.resolve("CHNA", date(2020, 2, 3)) is None
        assert resolver.chain_windows(self._POST) == ()
        assert resolver.report.chain_early_starts == 0

    def test_a_predecessor_that_runs_to_the_successors_row_moves_nothing(self) -> None:
        # The predecessor's span end (its last bar's next session, 2019-01-08) is not
        # earlier than the successor's first listing row, so rule 9 has no hole to give.
        resolver = ListingResolver(
            [
                _listing(self._PRE, "CHNA", date(2019, 1, 8)),
                _listing(self._POST, "CHNA", date(2019, 1, 8)),
            ],
            last_bar=lambda sid, start, before: date(2019, 1, 7) if sid == self._PRE else None,
            handover_sessions=5,
            chains=((self._PRE, self._POST),),
        )
        assert resolver.report.chain_early_starts == 0

    def test_accepted_relistings_names_a_predecessor_rekeyed_to_its_successor(self) -> None:
        resolver = ListingResolver(
            self._listings(),
            accepted_relistings=[self._PRE],
            chains=((self._PRE, self._POST),),
        )
        assert self._POST in resolver._accepted
        assert self._PRE not in resolver._accepted


# --- mergers (T248b, #1762): constructed in the shape T248's probe recorded ---

_MERGER_LISTINGS = [
    _listing("ACQE", "TARG", START),
    _listing("ACQR", "BUYR", START),
    _listing("OTHR", "OTHR", START),
]


def _cash_merger(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "cash-1",
        "acquiree_symbol": "TARG",
        "acquiree_cusip": "111111111",
        "acquirer_symbol": "BUYR",
        "acquirer_cusip": "222222222",
        "rate": 28,
        "effective_date": "2020-10-16",
        "process_date": "2020-10-16",
        "payable_date": "2020-10-16",
    }
    row.update(changes)
    return row


def _stock_merger(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "stock-1",
        "acquiree_symbol": "TARG",
        "acquiree_cusip": "111111111",
        "acquiree_rate": 1,
        "acquirer_symbol": "BUYR",
        "acquirer_cusip": "222222222",
        "acquirer_rate": 3.8859,
        "effective_date": "2020-10-16",
        "process_date": "2020-10-16",
    }
    row.update(changes)
    return row


def _stock_and_cash_merger(**changes: object) -> dict[str, object]:
    row: dict[str, object] = {
        "id": "both-1",
        "acquiree_symbol": "TARG",
        "acquiree_cusip": "111111111",
        "acquiree_rate": 1,
        "acquirer_symbol": "BUYR",
        "acquirer_cusip": "222222222",
        "acquirer_rate": 1.25,
        "cash_rate": 3.5,
        "effective_date": "2020-10-16",
        "process_date": "2020-10-16",
        "payable_date": "2020-10-16",
    }
    row.update(changes)
    return row


def _parse_mergers(payload: dict[str, object], **kwargs: Any) -> Any:
    merger_resolver = ListingResolver(_MERGER_LISTINGS)
    return parse_corporate_actions(
        payload,
        merger_resolver.resolve_action,
        partial(merger_resolver.lead, actions=True),
        **kwargs,
    )


class TestMergerParsing:
    def test_a_cash_merger(self) -> None:
        parsed = _parse_mergers({"cash_mergers": [_cash_merger()]})
        [m] = parsed.mergers
        assert (m.security_id, m.kind, m.acquirer_security_id) == ("ACQE", "cash", "ACQR")
        assert (m.cash_per_share, m.share_ratio) == (28.0, None)
        assert (m.acquiree_symbol, m.acquiree_cusip) == ("TARG", "111111111")
        assert (m.acquirer_symbol, m.acquirer_cusip) == ("BUYR", "222222222")
        assert (m.effective_date, m.process_date, m.payable_date) == (
            date(2020, 10, 16),
            date(2020, 10, 16),
            date(2020, 10, 16),
        )
        assert m.source_action_id == "cash-1" and m.source == "alpaca"
        assert parsed.actions == ()
        assert parsed.unsupported == ()

    def test_the_stamp_is_the_close_of_the_first_session_after_process_date(self) -> None:
        # Fri 2020-10-16 -> Mon 2020-10-19 16:00 EDT = 20:00 UTC.
        [m] = _parse_mergers({"cash_mergers": [_cash_merger()]}).mergers
        assert m.known_at == datetime(2020, 10, 19, 20, tzinfo=UTC)
        assert m.known_at == announcement_date_known_at(date(2020, 10, 16))

    def test_no_look_ahead_a_merger_is_never_known_by_the_close_of_its_process_date(self) -> None:
        # The effective date is in the past of the stamp, not the stamp:
        # a deal effective 2020-09-30 and processed 2020-10-15 is unknown
        # until the close of Fri 2020-10-16, and not by Thu's close.
        row = _cash_merger(effective_date="2020-09-30", process_date="2020-10-15")
        [m] = _parse_mergers({"cash_mergers": [row]}).mergers
        assert m.known_at == session_close(date(2020, 10, 16))
        assert m.known_at > session_close(date(2020, 10, 15))
        assert m.known_at > session_close(m.effective_date)
        # Process date on a weekend: the next session's close, not Friday's.
        [m] = _parse_mergers({"cash_mergers": [_cash_merger(process_date="2020-10-17")]}).mergers
        assert m.known_at == datetime(2020, 10, 19, 20, tzinfo=UTC)

    def test_a_stock_merger_ratio_and_no_cash(self) -> None:
        [m] = _parse_mergers({"stock_mergers": [_stock_merger()]}).mergers
        assert (m.kind, m.share_ratio, m.cash_per_share) == ("stock", 3.8859, None)
        assert m.payable_date is None

    def test_a_stock_merger_with_acquiree_rate_four_divides(self) -> None:
        row = _stock_merger(acquiree_rate=4, acquirer_rate=2)
        [m] = _parse_mergers({"stock_mergers": [row]}).mergers
        assert m.share_ratio == 0.5

    def test_a_stock_and_cash_merger_has_both(self) -> None:
        [m] = _parse_mergers({"stock_and_cash_mergers": [_stock_and_cash_merger()]}).mergers
        assert (m.kind, m.share_ratio, m.cash_per_share) == ("stock_and_cash", 1.25, 3.5)

    def test_a_cash_merger_with_no_acquirer_or_one_that_resolves_to_nothing(self) -> None:
        bare = _cash_merger(id="a")
        for field_name in ("acquirer_symbol", "acquirer_cusip"):
            del bare[field_name]
        unknown = _cash_merger(id="b", acquirer_symbol="NOBODY")
        parsed = _parse_mergers({"cash_mergers": [bare, unknown]})
        assert [(m.source_action_id, m.acquirer_security_id) for m in parsed.mergers] == [
            ("a", None),
            ("b", None),
        ]
        assert [(m.acquirer_symbol, m.acquirer_cusip) for m in parsed.mergers] == [
            ("", ""),
            ("NOBODY", "222222222"),
        ]
        assert parsed.unresolved == ()

    def test_the_acquiree_resolves_on_the_last_session_before_the_effective_date(self) -> None:
        # The ticker changed on the effective date: the acquiree is the
        # holder of TARG the session before (spec "Resolution").
        merger_resolver = ListingResolver(
            [
                _listing("ACQE", "TARG", START),
                _listing("NEWCO", "TARG", date(2020, 10, 16)),
                _listing("ACQR", "BUYR", START),
            ]
        )
        parsed = parse_corporate_actions(
            {"cash_mergers": [_cash_merger()]}, merger_resolver.resolve_action
        )
        assert [m.security_id for m in parsed.mergers] == ["ACQE"]

    def test_the_acquirer_resolves_on_the_first_session_on_or_after_the_effective_date(
        self,
    ) -> None:
        # BUYR belongs to NEWB from Mon 2020-10-19; the effective date is a
        # Saturday, so the first session on or after it is that Monday.
        merger_resolver = ListingResolver(
            [
                _listing("ACQE", "TARG", START),
                _listing("OLDB", "BUYR", START),
                _listing("NEWB", "BUYR", date(2020, 10, 19)),
            ]
        )
        row = _stock_merger(effective_date="2020-10-17", process_date="2020-10-17")
        parsed = parse_corporate_actions({"stock_mergers": [row]}, merger_resolver.resolve_action)
        assert [m.acquirer_security_id for m in parsed.mergers] == ["NEWB"]

    def test_rows_are_kept_by_process_date_whatever_the_effective_date(self) -> None:
        late = _cash_merger(id="late", effective_date="2018-01-02", process_date="2020-10-15")
        early = _cash_merger(id="early", effective_date="2020-10-30", process_date="2020-09-01")
        out = _cash_merger(id="out", effective_date="2020-10-15", process_date="2020-11-02")
        parsed = _parse_mergers(
            {"cash_mergers": [late, early, out]},
            process_start=date(2020, 10, 1),
            process_end=date(2020, 10, 31),
        )
        assert [m.source_action_id for m in parsed.mergers] == ["late"]
        assert parsed.merger_rows_refused == ()

    @pytest.mark.parametrize(
        ("category", "row", "why"),
        [
            ("cash_mergers", _cash_merger(id=None), "no id"),
            ("cash_mergers", _cash_merger(id=""), "no id"),
            ("cash_mergers", _cash_merger(effective_date=None), "effective_date"),
            ("cash_mergers", _cash_merger(effective_date="soon"), "effective_date"),
            ("cash_mergers", _cash_merger(process_date=None), "process_date"),
            ("cash_mergers", _cash_merger(process_date="2020-13-01"), "process_date"),
            ("cash_mergers", _cash_merger(rate=0), "positive finite"),
            ("cash_mergers", _cash_merger(rate=-1), "positive finite"),
            ("cash_mergers", _cash_merger(rate=float("inf")), "positive finite"),
            ("cash_mergers", _cash_merger(rate=float("nan")), "positive finite"),
            ("cash_mergers", _cash_merger(rate="28"), "positive finite"),
            ("cash_mergers", _cash_merger(rate=True), "positive finite"),
            ("cash_mergers", _cash_merger(rate=None), "do not match the kind"),
            ("cash_mergers", _cash_merger(acquirer_rate=1), "do not match the kind"),
            ("stock_mergers", _stock_merger(cash_rate=2), "do not match the kind"),
            ("stock_mergers", _stock_merger(rate=2), "do not match the kind"),
            ("stock_mergers", _stock_merger(acquiree_rate=None), "do not match the kind"),
            ("stock_mergers", _stock_merger(acquirer_rate=0), "positive finite"),
            ("stock_mergers", _stock_merger(acquirer_symbol=""), "empty acquirer_symbol"),
            ("stock_mergers", _stock_merger(acquirer_symbol=None), "empty acquirer_symbol"),
            ("stock_and_cash_mergers", _stock_and_cash_merger(cash_rate=None), "do not match"),
            ("stock_and_cash_mergers", _stock_and_cash_merger(cash_rate=-3), "positive finite"),
            ("stock_and_cash_mergers", _stock_and_cash_merger(acquiree_rate=2), "acquiree_rate"),
            ("stock_and_cash_mergers", _stock_and_cash_merger(acquirer_symbol=""), "empty acq"),
            ("cash_mergers", _cash_merger(acquiree_symbol=""), "no acquiree_symbol"),
            ("cash_mergers", "not a row", "not an object"),
        ],
    )
    def test_a_bad_row_is_refused_and_named_and_the_others_are_kept(
        self, category: str, row: object, why: str
    ) -> None:
        good = _cash_merger(id="good", acquiree_symbol="OTHR", acquirer_symbol="BUYR")
        rows = [row, good] if category == "cash_mergers" else [row]
        payload = {category: rows}
        if category != "cash_mergers":
            payload["cash_mergers"] = [good]
        parsed = _parse_mergers(payload)
        assert [m.source_action_id for m in parsed.mergers] == ["good"]
        [named] = parsed.merger_rows_refused
        assert why in named

    def test_a_cusip_only_stock_row_is_refused(self) -> None:
        # The probe's 34 stock rows with an empty acquirer_symbol (CUSIP only).
        row = _stock_merger(acquirer_symbol="", acquirer_cusip="00130H105")
        parsed = _parse_mergers({"stock_mergers": [row]})
        assert parsed.mergers == () and len(parsed.merger_rows_refused) == 1
        assert parsed.unresolved == ()

    def test_a_same_symbol_row_is_refused_before_resolution_naming_both_cusips(self) -> None:
        # The probe's CVR and escrow lines: acquirer_symbol == acquiree_symbol.
        cvr = _cash_merger(
            id="cvr",
            acquiree_symbol="032CVR011",
            acquiree_cusip="032CVR011",
            acquirer_symbol="032CVR011",
            acquirer_cusip="032CVR011",
        )
        escrow = _stock_and_cash_merger(
            id="escrow",
            acquiree_symbol="TARG",
            acquirer_symbol="TARG",
            acquirer_cusip="010ESC036",
        )
        parsed = _parse_mergers({"cash_mergers": [cvr], "stock_and_cash_mergers": [escrow]})
        assert parsed.mergers == ()
        assert parsed.unresolved == ()  # refused before resolution
        assert len(parsed.merger_rows_refused) == 2
        named = next(r for r in parsed.merger_rows_refused if "escrow" in r)
        assert "111111111" in named and "010ESC036" in named

    def test_an_unresolved_acquiree_or_stock_acquirer_is_reported_not_returned(self) -> None:
        rows = {
            "cash_mergers": [_cash_merger(id="a", acquiree_symbol="GONE")],
            "stock_mergers": [_stock_merger(id="b", acquirer_symbol="NOBODY")],
        }
        parsed = _parse_mergers(rows)
        assert parsed.mergers == ()
        assert sorted(parsed.unresolved) == [
            ("GONE", date(2020, 10, 16)),
            ("NOBODY", date(2020, 10, 16)),
        ]
        assert parsed.merger_rows_refused == ()

    def test_an_acquirer_that_resolves_to_the_acquiree_is_counted_merger_self(self) -> None:
        # A holding-company reorganisation: another symbol, the same security.
        def same_company(symbol: str, _session: date) -> str | None:
            return "ACQE" if symbol in ("TARG", "HOLD") else None

        parsed = parse_corporate_actions(
            {"stock_mergers": [_stock_merger(acquirer_symbol="HOLD")]}, same_company
        )
        assert parsed.mergers == () and parsed.merger_self == 1
        assert parsed.merger_rows_refused == ()

    def test_two_ids_for_one_acquiree_and_effective_date_are_both_returned_and_named(self) -> None:
        # The probe's AKUMQ: a stock-and-cash row and a stock row of one deal.
        parsed = _parse_mergers(
            {
                "stock_and_cash_mergers": [_stock_and_cash_merger(id="x")],
                "stock_mergers": [_stock_merger(id="y")],
            }
        )
        assert sorted(m.source_action_id for m in parsed.mergers) == ["x", "y"]
        assert parsed.merger_conflict == ("TARG 2020-10-16",)
        # Two ids for different effective dates are not a conflict.
        parsed = _parse_mergers(
            {
                "cash_mergers": [
                    _cash_merger(id="x"),
                    _cash_merger(id="y", effective_date="2020-10-23"),
                ]
            }
        )
        assert len(parsed.mergers) == 2 and parsed.merger_conflict == ()

    def test_an_identical_repeat_is_one_record(self) -> None:
        parsed = _parse_mergers({"cash_mergers": [_cash_merger(), _cash_merger()]})
        assert len(parsed.mergers) == 1

    def test_differing_rows_of_one_id_are_revisions_in_stamp_order(self) -> None:
        first = _cash_merger(rate=28)
        second = _cash_merger(rate=29, process_date="2020-10-20")
        parsed = _parse_mergers({"cash_mergers": [second, first]})
        assert [(m.cash_per_share, m.known_at) for m in parsed.mergers] == [
            (28.0, datetime(2020, 10, 19, 20, tzinfo=UTC)),
            (29.0, datetime(2020, 10, 21, 20, tzinfo=UTC)),
        ]

    def test_two_differing_rows_with_one_stamp_are_left_out_and_named(self) -> None:
        parsed = _parse_mergers(
            {
                "cash_mergers": [
                    _cash_merger(rate=28),
                    _cash_merger(rate=29),
                    _cash_merger(id="other", acquiree_symbol="OTHR"),
                ]
            }
        )
        assert [m.source_action_id for m in parsed.mergers] == ["other"]
        assert parsed.merger_unordered == ("TARG cash-1",)

    def test_a_merger_never_changes_the_other_parsed_records(self) -> None:
        base = _json("corporate_actions.json")
        with_mergers = {
            **base,
            "cash_mergers": [_cash_merger(acquiree_symbol="KO", acquirer_symbol="")],
            "stock_mergers": [_stock_merger(), "junk"],
        }
        listing_resolver = ListingResolver(LISTINGS + _MERGER_LISTINGS)
        plain = parse_corporate_actions(base, listing_resolver.resolve)
        mixed = parse_corporate_actions(with_mergers, listing_resolver.resolve)
        assert mixed.actions == plain.actions
        assert mixed.symbol_changes == plain.symbol_changes
        assert mixed.unsupported == plain.unsupported == ()
        assert len(mixed.mergers) == 2 and len(mixed.merger_rows_refused) == 1

    def test_a_non_list_merger_category_fails_the_parse_like_any_other(self) -> None:
        with pytest.raises(ValueError, match="cash_mergers"):
            _parse_mergers({"cash_mergers": {"id": "x"}})

    def test_the_record_validates_its_own_shape(self) -> None:
        good = _parse_mergers({"cash_mergers": [_cash_merger()]}).mergers[0]
        with pytest.raises(ValueError, match="share_ratio"):
            dataclasses.replace(good, share_ratio=2.0)
        with pytest.raises(ValueError, match="acquirer_security_id"):
            dataclasses.replace(
                good, kind="stock", share_ratio=1.0, cash_per_share=None, acquirer_security_id=None
            )
        with pytest.raises(ValueError, match="positive"):
            dataclasses.replace(good, cash_per_share=0.0)
        with pytest.raises(ValueError, match="source_action_id"):
            dataclasses.replace(good, source_action_id="")
        with pytest.raises(ValueError, match="tz-aware"):
            dataclasses.replace(good, known_at=datetime(2020, 10, 19, 20))  # noqa: DTZ001


class TestMergerSource:
    def _source(self, payload: Any, *, listings: list[dict[str, object]] | None = None) -> Any:
        calls: list[tuple[date, date]] = []

        def fetch(start: date, end: date) -> Any:
            calls.append((start, end))
            if isinstance(payload, Exception):
                raise payload
            return payload

        source = AlpacaPriceSource(
            ListingResolver(listings or _MERGER_LISTINGS),
            fetch_mergers=fetch,
            settings=_settings(),
        )
        source.calls = calls
        return source

    def test_a_symbol_less_request_over_the_process_date_range(self) -> None:
        source = self._source(
            {
                "cash_mergers": [
                    _cash_merger(id="in"),
                    _cash_merger(id="before", process_date="2020-09-30"),
                    _cash_merger(id="after", process_date="2020-11-02"),
                ],
                "spin_offs": [_spinoff()],
            }
        )
        result = source.mergers(date(2020, 10, 1), date(2020, 10, 31))
        assert source.calls == [(date(2020, 10, 1), date(2020, 10, 31))]
        assert [m.source_action_id for m in result] == ["in"]
        assert isinstance(result[0], Merger)
        assert source.last_actions_report.mergers == tuple(result)

    def test_only_resolved_acquirees_are_returned_and_the_rest_reported(self) -> None:
        source = self._source(
            {"cash_mergers": [_cash_merger(id="a"), _cash_merger(id="b", acquiree_symbol="GONE")]}
        )
        result = source.mergers(date(2020, 10, 1), date(2020, 10, 31))
        assert [m.source_action_id for m in result] == ["a"]
        assert source.last_actions_report.unresolved == (("GONE", date(2020, 10, 16)),)

    def test_the_acquiree_resolves_at_its_effective_date_not_the_run_day(self) -> None:
        # The record is processed long after the deal closed (open question
        # 41), and the ticker has since passed to another company: the
        # acquiree is the holder the session before the effective date.
        source = self._source(
            {"cash_mergers": [_cash_merger(process_date="2020-12-01")]},
            listings=[
                *_MERGER_LISTINGS,
                _listing("LATER", "TARG", date(2020, 11, 2)),
            ],
        )
        [m] = source.mergers(date(2020, 12, 1), date(2020, 12, 1))
        assert m.security_id == "ACQE"

    def test_bad_arguments_are_refused(self) -> None:
        source = self._source({})
        with pytest.raises(ValueError, match="after end"):
            source.mergers(date(2020, 11, 1), date(2020, 10, 1))
        assert source.calls == []

    def test_a_malformed_response_is_counted_not_raised(self) -> None:
        for bad in ({"cash_mergers": {"id": "x"}}, ValueError("two pages disagree")):
            source = self._source(bad)
            assert source.mergers(date(2020, 10, 1), date(2020, 10, 31)) == []
            assert source.last_actions_report.malformed_categories == (
                "cash_mergers",
                "stock_mergers",
                "stock_and_cash_mergers",
            )

    @pytest.mark.parametrize("error", _PERMANENT_ERRORS)
    def test_a_permanent_error_raises(self, error: Exception) -> None:
        # #3631: as for name changes, only a transient error is tolerated.
        source = self._source(error)
        with pytest.raises(type(error)) as raised:
            source.mergers(date(2020, 10, 1), date(2020, 10, 31))
        assert raised.value is error

    @pytest.mark.parametrize("error", _TRANSIENT_ERRORS)
    def test_a_transport_error_is_counted_not_raised(self, error: Exception) -> None:
        source = self._source(error)
        assert source.mergers(date(2020, 10, 1), date(2020, 10, 31)) == []
        assert source.last_actions_report.unanswered_categories == (
            "cash_mergers",
            "stock_mergers",
            "stock_and_cash_mergers",
        )

    def test_the_default_request_is_symbol_less_and_asks_for_the_three_types(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        from alpaca.data.enums import CorporateActionsType

        from tradepartner.adapters import alpaca_raw

        seen: list[Any] = []

        def scan(types: Any, start: date, end: date, *, settings: Any = None) -> dict[str, Any]:
            seen.append((list(types), start, end))
            return {"cash_mergers": []}

        monkeypatch.setattr(alpaca_raw, "corporate_actions_scan", scan)
        payload = _default_fetch_mergers(
            date(2020, 10, 1), date(2020, 10, 31), settings=_settings()
        )
        assert payload == {"cash_mergers": []}
        assert seen == [
            (
                [
                    CorporateActionsType.CASH_MERGER,
                    CorporateActionsType.STOCK_MERGER,
                    CorporateActionsType.STOCK_AND_CASH_MERGER,
                ],
                date(2020, 10, 1),
                date(2020, 10, 31),
            )
        ]

    def test_corporate_actions_is_the_same_with_and_without_merger_categories(self) -> None:
        recorded = _Recorded()
        merger_rows = {
            "cash_mergers": [_cash_merger(acquiree_symbol="KO", acquirer_symbol="")],
            "stock_mergers": [_stock_merger(acquiree_symbol="AAPL", acquirer_symbol="MSFT")],
            "stock_and_cash_mergers": [_stock_and_cash_merger(acquiree_symbol="MSFT")],
        }

        def with_mergers(symbols: list[str], start: date, end: date) -> Any:
            return {**recorded.actions(symbols, start, end), **merger_rows}

        def build(fetch: Any) -> AlpacaPriceSource:
            return AlpacaPriceSource(
                ListingResolver(LISTINGS),
                fetch_bars=recorded.bars,
                fetch_actions=fetch,
                settings=_settings(),
            )

        ids = ["SEC_AAPL", "SEC_MSFT", "SEC_KO"]
        start, end = date(2020, 8, 1), date(2020, 10, 31)
        plain = build(recorded.actions)
        mixed = build(with_mergers)
        assert mixed.corporate_actions(ids, start, end) == plain.corporate_actions(ids, start, end)
        assert mixed.last_actions_report == plain.last_actions_report
        assert mixed.last_actions_report is not None
        assert mixed.last_actions_report.mergers == ()


class TestReturnLead:
    """#4103: a stored change into a symbol the security never filed under
    (Vroom's `VRM -> VRMMQ` in bankruptcy) ended its span under the old
    symbol, and Alpaca serves the old symbol again once the line relists
    under it (Vroom emerged on NASDAQ as `VRM`). While no other security of
    the master lists the old symbol after the change and the registrant
    still files, the old symbol leads to it from the change on."""

    VRM = "0001580864"
    CHANGED = date(2024, 12, 2)
    LISTINGS: ClassVar[list[dict[str, object]]] = [
        _listing(VRM, "VRM", date(2020, 5, 18)),
        _listing(VRM, "VRM", date(2020, 8, 12), "Common Stock, $0.001 par value"),
    ]
    FACTS: ClassVar[list[dict[str, object]]] = [
        _shares(VRM, date(2024, 10, 31), 1786000, date(2024, 11, 6)),
        _shares(VRM, date(2026, 7, 31), 5480000, date(2026, 8, 5)),
    ]

    def _resolver(
        self,
        listings: list[dict[str, object]] | None = None,
        facts: list[dict[str, object]] | None = None,
        as_of: date = RUN_DAY,
        listed: tuple[str, ...] = ("VRM",),
        assets: tuple[str, ...] = ("VRM",),
    ) -> ListingResolver:
        return ListingResolver(
            listings if listings is not None else self.LISTINGS,
            _evidence(
                facts if facts is not None else self.FACTS,
                as_of=as_of,
                listed_symbols=listed,
                asset_symbols=assets,
            ),
            symbol_changes=[_change(self.VRM, "VRM", "VRMMQ", self.CHANGED)],
        )

    def test_the_old_symbol_leads_to_the_relisted_registrant(self) -> None:
        resolver = self._resolver()
        day = date(2026, 9, 15)
        assert resolver.resolve("VRM", day) is None  # the change ended the span
        assert resolver.resolve("VRMMQ", day) == self.VRM
        assert resolver.lead("VRM", day) == self.VRM
        assert resolver.lead("VRM", day, actions=True) == self.VRM
        assert resolver.holds(self.VRM, day)
        assert resolver.holds(self.VRM, day, actions=True)
        assert resolver.symbols(self.VRM, date(2026, 9, 1), date(2026, 9, 30)) == ["VRMMQ", "VRM"]
        assert resolver.returned_from(self.VRM, "VRM") == self.CHANGED
        assert resolver.report.return_leads == 1
        # Before the change the span answers, not the lead.
        assert resolver.resolve("VRM", date(2024, 11, 29)) == self.VRM
        assert resolver.lead("VRM", date(2024, 11, 29)) is None

    def test_another_registrant_listing_the_old_symbol_takes_no_lead(self) -> None:
        other = "0009999999"
        listings = [*self.LISTINGS, _listing(other, "VRM", date(2025, 6, 2), "Common Stock")]
        resolver = self._resolver(listings)
        assert resolver.lead("VRM", date(2026, 9, 15)) is None
        assert resolver.resolve("VRM", date(2026, 9, 15)) == other
        assert resolver.report.return_leads == 0

    def test_a_symbol_alpaca_does_not_list_takes_no_lead(self) -> None:
        # Howard Hughes' HHC -> HHH (2023-08-14) is a rename: Alpaca's assets
        # snapshot does not list HHC, so no lead, however the company files.
        resolver = self._resolver(listed=())
        assert resolver.lead("VRM", date(2026, 9, 15)) is None
        assert resolver.report.return_leads == 0

    def test_an_asset_still_trading_as_the_new_symbol_takes_no_lead(self) -> None:
        # quant-auditor on #4149: HLTH -> HLTHQ, HLTHQ still an (OTC) asset
        # while another issuer lists HLTH on NASDAQ: HLTH is not the
        # bankrupt line's, whatever the master knows of its new holder.
        resolver = self._resolver(assets=("VRM", "VRMMQ"))
        assert resolver.lead("VRM", date(2026, 9, 15)) is None
        assert resolver.report.return_leads == 0

    def test_a_registrant_that_stopped_filing_takes_no_lead(self) -> None:
        # A liquidated name: no count since the change, quiet by the run.
        resolver = self._resolver(facts=self.FACTS[:1])
        assert resolver.lead("VRM", date(2026, 9, 15)) is None
        assert resolver.report.return_leads == 0

    def test_a_rename_its_cover_pages_show_takes_no_lead(self) -> None:
        listings = [*self.LISTINGS, _listing(self.VRM, "VRMMQ", date(2025, 2, 3), "Common Stock")]
        resolver = self._resolver(listings)
        assert resolver.lead("VRM", date(2026, 9, 15)) is None
        assert resolver.report.return_leads == 0

    def test_a_count_filed_after_the_run_gives_no_lead(self) -> None:
        # No look-ahead: on 2026-08-04 the registrant's first count since the
        # change (known 2026-08-05) is not yet filed, and it went quiet.
        resolver = self._resolver(as_of=date(2026, 8, 4))
        assert resolver.lead("VRM", date(2026, 8, 3)) is None
        assert resolver.report.return_leads == 0

    def test_the_old_symbol_is_asked_without_asof_after_the_change(self) -> None:
        sid, changed = "SEC_OLDX", date(2020, 6, 1)
        resolver = ListingResolver(
            [_listing(sid, "KOX", date(2019, 1, 2), "Common Stock")],
            _evidence(
                [_shares(sid, date(2020, 6, 30), 1000, date(2020, 7, 15))],
                as_of=date(2020, 8, 10),
                listed_symbols=("KOX",),
            ),
            symbol_changes=[_change(sid, "KOX", "KOXQ", changed)],
        )
        calls: list[tuple[list[str], date | None]] = []

        def fetch(
            symbols: list[str], start: date, end: date, *, asof: date | None = None
        ) -> dict[str, Any]:
            calls.append((symbols, asof))
            payload = _json("daily_bars.json")
            payload["bars"] = {"KOX": copy.deepcopy(payload["bars"]["KO"])}
            return payload

        source = AlpacaPriceSource(resolver, fetch_bars=fetch, settings=_settings())
        bars = source.bars([sid], date(2020, 8, 3), date(2020, 8, 7))
        assert (["KOX", "KOXQ"], None) in calls
        assert {b.security_id for b in bars} == {sid}
        assert len(bars) == 5
