"""#4104 rule 5: a Form 25 whose title the class rules cannot place ends the
issuer's one equity class on its exchange, and never common stock for a
notes, preferred or other-class notice."""

from datetime import UTC, date, datetime, timedelta

import pytest

from tradepartner.adapters.filings import DelistingFiling
from tradepartner.store.delistings import build_delistings
from tradepartner.store.master import MasterBuild

CIK = "0001163302"
KNOWN = datetime(2019, 8, 2, 17, 31, tzinfo=UTC)
FILED = datetime(2025, 6, 18, 20, tzinfo=UTC)
NOW = datetime(2026, 12, 5, tzinfo=UTC)


def _listing(sid: str, title: str | None, *, known_at: datetime = KNOWN) -> dict[str, object]:
    return {
        "security_id": sid,
        "ticker": "X",
        "exchange": "NYSE",
        "class_title": title,
        "valid_from": known_at.date(),
        "known_at": known_at,
        "ingested_at": NOW,
        "source": "edgar",
        "provenance": "filing",
        "retracted": False,
    }


def _master(*listings: dict[str, object]) -> MasterBuild:
    ids = sorted({str(row["security_id"]) for row in listings})
    return MasterBuild(
        securities=tuple({"security_id": sid, "cik": CIK, "known_at": KNOWN} for sid in ids),
        listings=listings,
        unmatched_snapshot=(),
        missing_benchmarks=(),
    )


def _ended(
    title: str,
    master: MasterBuild,
    *,
    exchange: str = "NYSE",
    reregistrations: dict[str, list[datetime]] | None = None,
) -> list[str]:
    filing = DelistingFiling(CIK, "25-NSE", title, exchange, "0000876661-25-000453", FILED)
    build = build_delistings(
        (filing,),
        master,
        ingested_at=NOW,
        reregistrations={} if reregistrations is None else reregistrations,
    )
    return sorted(str(row["security_id"]) for row in build.delistings)


def test_x_common_stock_ends_its_only_equity_class() -> None:
    # U.S. Steel's 2025 25-NSE: "Common Stock" against the cover page's
    # "United States Steel Corporation Common Stock" (no rule 1-4 match).
    master = _master(_listing(CIK, "United States Steel Corporation Common Stock"))
    assert _ended("Common Stock", master) == [CIK]


@pytest.mark.parametrize(
    "title",
    [
        "8.25% Senior Notes due 2028",
        "Depositary Shares, each representing 1/1000th of a share of Series A Preferred Stock",
        "Preferred Share Purchase Rights",
        "Warrants to purchase one-half of a share of Common Stock",
        "Units, each consisting of one share of Common Stock and one Warrant",
    ],
)
def test_other_class_notice_never_ends_common(title: str) -> None:
    master = _master(_listing(CIK, "United States Steel Corporation Common Stock"))
    assert _ended(title, master) == []


def test_equity_part_of_a_compound_notice_ends_the_equity_class() -> None:
    # LXP's 25-NSE names its common and its preferred; only the common line is listed.
    master = _master(
        _listing(CIK, "Shares of beneficial interest, par value $0.0001, classified as Common")
    )
    title = "Common Stock (Maryland REIT); 6.5% Series C Cumulative Convertible Preferred Stock"
    assert _ended(title, master) == [CIK]


def test_two_equity_classes_are_never_guessed() -> None:
    master = _master(
        _listing(CIK, "Class A Common Stock, $0.01 par value"),
        _listing(f"{CIK}:class-b", "Class B Common Stock, $0.01 par value"),
    )
    assert _ended("Common Stock", master) == []


def test_a_warrant_line_titled_with_common_is_not_a_second_equity_class() -> None:
    # SLNO: the warrants (SLNOW) carry a "Common Stock ... underlying the
    # warrants" title; the 25-NSE for "Common Stock" ends the common line only.
    master = _master(
        _listing(CIK, "Common Stock, $0.001 par value"),
        _listing(f"{CIK}:common-stock", "Common Stock, $0.001 per value, underlying the warrants"),
    )
    assert _ended("Common Stock", master) == [CIK]


def test_a_class_letter_must_match() -> None:
    master = _master(_listing(CIK, "Class A Shares"))
    assert _ended("Class B Common Stock", master) == []
    assert _ended("Class A Common Stock", master) == [CIK]


def test_other_exchange_and_later_listing_titles_do_not_count() -> None:
    master = _master(_listing(CIK, "United States Steel Corporation Common Stock"))
    assert _ended("Common Stock", master, exchange="NYSE_AMERICAN") == []
    # No look-ahead: a class whose only listing became known after the
    # filing's acceptance cannot be the one it ends.
    late = datetime(2025, 7, 1, tzinfo=UTC)
    master = _master(_listing(CIK, "United States Steel Corporation Common Stock", known_at=late))
    assert _ended("Common Stock", master) == []
    assert late.date() > date(2025, 6, 18)


def test_the_rule_waits_for_the_callers_reregistrations() -> None:
    # A caller that passes no re-registration evidence gets rules 1-4 only.
    master = _master(_listing(CIK, "United States Steel Corporation Common Stock"))
    filing = DelistingFiling(CIK, "25-NSE", "Common Stock", "NYSE", "acc", FILED)
    assert build_delistings((filing,), master, ingested_at=NOW).delistings == ()


def test_a_reregistration_just_before_the_form_25_blocks_the_guess() -> None:
    # TE Connectivity's 2024 redomicile: an 8-K12B the same day as the 25-NSE
    # for "Registered Shares"; the line kept trading under the new registrant.
    master = _master(_listing(CIK, "Common Shares, CHF 0.57 par value"))
    same_day = {CIK: [FILED - timedelta(hours=1)]}
    assert _ended("Registered Shares", master, reregistrations=same_day) == []
    week_before = {CIK: [FILED - timedelta(days=7)]}
    assert _ended("Registered Shares", master, reregistrations=week_before) == []
    # No look-ahead: a registration accepted after the Form 25 (or long
    # before it) does not change the row known at the Form 25's acceptance.
    later = {CIK: [FILED + timedelta(minutes=1), FILED - timedelta(days=60)]}
    assert _ended("Registered Shares", master, reregistrations=later) == [CIK]
