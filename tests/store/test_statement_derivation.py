"""Worked examples for the point-in-time quarter / TTM derivation (#3914)."""

from datetime import UTC, date, datetime

import pytest

from tradepartner.store.statement_derivation import (
    DerivedFact,
    ReportedFact,
    derive_statement_facts,
    latest_by_basis,
)

EARLY = datetime(2025, 2, 1, tzinfo=UTC)
LATE = datetime(2025, 4, 1, tzinfo=UTC)
AS_OF = datetime(2025, 5, 1, tzinfo=UTC)


def fact(
    start: str | None, end: str, value: float, known: datetime = EARLY, name: str = "revenue"
) -> ReportedFact:
    """A stored row; `period_days` is `period_end - period_start`, as the store has it."""
    e = date.fromisoformat(end)
    s = date.fromisoformat(start) if start else None
    return ReportedFact(name, value, s, e, (e - s).days if s else 0, known)


def one(rows: list[ReportedFact], basis: str, end: str, at: datetime = AS_OF) -> DerivedFact:
    got = [
        r
        for r in derive_statement_facts(rows, at)
        if r.basis == basis and r.period_end == date.fromisoformat(end)
    ]
    assert len(got) == 1, got
    return got[0]


CAL_2024 = [
    fact("2024-01-01", "2024-03-31", 10),
    fact("2024-01-01", "2024-06-30", 25),
    fact("2024-01-01", "2024-09-30", 45),
    fact("2024-01-01", "2024-12-31", 70, LATE),
]


def test_q1_is_the_reported_three_months() -> None:
    q = one([fact("2024-01-01", "2024-03-31", 10)], "quarter", "2024-03-31")
    assert (q.value, q.period_start, q.period_days, q.reason) == (10, date(2024, 1, 1), 90, None)


def test_q2_is_h1_less_q1() -> None:
    q = one(CAL_2024[:2], "quarter", "2024-06-30")
    assert (q.value, q.period_start, q.period_days) == (15, date(2024, 4, 1), 90)


def test_q3_is_nine_months_less_h1() -> None:
    q = one(CAL_2024[1:3], "quarter", "2024-09-30")
    assert (q.value, q.period_start, q.period_days) == (20, date(2024, 7, 1), 91)


def test_q4_is_annual_less_nine_months_known_when_both_are() -> None:
    q = one(CAL_2024[2:], "quarter", "2024-12-31")
    assert (q.value, q.period_start, q.period_days, q.known_at) == (
        25,
        date(2024, 10, 1),
        91,
        LATE,
    )
    annual = one(CAL_2024[2:], "annual", "2024-12-31")
    assert (annual.value, annual.period_days) == (70, 365)


def test_ytd_without_an_earlier_figure_is_null_never_guessed() -> None:
    q = one([fact("2024-01-01", "2024-09-30", 45)], "quarter", "2024-09-30")
    assert q.value is None and q.period_days is None and "no earlier figure" in (q.reason or "")


def test_ytd_whose_earlier_figure_leaves_two_quarters_is_null() -> None:
    q = one([CAL_2024[0], CAL_2024[2]], "quarter", "2024-09-30")  # 9M less Q1: six months
    assert q.value is None and "not one quarter" in (q.reason or "")


def test_a_reported_three_months_wins_over_a_subtraction() -> None:
    rows = [*CAL_2024[:2], fact("2024-04-01", "2024-06-30", 14)]
    assert one(rows, "quarter", "2024-06-30").value == 14
    # ...and over a subtraction that could not be made
    rows = [CAL_2024[1], fact("2024-04-01", "2024-06-30", 14)]
    assert one(rows, "quarter", "2024-06-30").value == 14


def test_ttm_sums_four_abutting_quarters_with_the_latest_known_at() -> None:
    ttm = one(CAL_2024, "ttm", "2024-12-31")
    assert (ttm.value, ttm.period_start, ttm.period_days, ttm.known_at, ttm.reason) == (
        70,
        date(2024, 1, 1),
        365,
        LATE,
        None,
    )


def test_ttm_crosses_a_fiscal_year() -> None:
    rows = [*CAL_2024, fact("2025-01-01", "2025-03-31", 12, LATE)]
    ttm = one(rows, "ttm", "2025-03-31")
    assert (ttm.value, ttm.period_start) == (15 + 20 + 25 + 12, date(2024, 4, 1))


def test_ttm_with_a_missing_quarter_is_null_with_a_reason() -> None:
    rows = [fact("2024-01-01", "2024-03-31", 10), fact("2024-07-01", "2024-09-30", 20)]
    ttm = one(rows, "ttm", "2024-09-30")
    assert ttm.value is None and ttm.reason == (
        "no quarter ending 2024-06-30 (four abutting quarters needed)"
    )


def test_ttm_over_an_underivable_quarter_is_null_with_its_reason() -> None:
    rows = [CAL_2024[0], CAL_2024[2], CAL_2024[3]]  # H1 missing: Q3 cannot be made
    ttm = one(rows, "ttm", "2024-12-31")
    assert ttm.value is None and "quarter ending 2024-09-30 is unknown" in (ttm.reason or "")


def test_fiscal_year_ending_in_june_with_52_week_quarters() -> None:
    rows = [
        fact("2023-07-02", "2023-09-30", 10),  # 13 weeks
        fact("2023-07-02", "2023-12-30", 25),
        fact("2023-07-02", "2024-03-30", 45),
        fact("2023-07-02", "2024-06-29", 70),  # 52 weeks
    ]
    q4 = one(rows, "quarter", "2024-06-29")
    assert (q4.value, q4.period_start, q4.period_days) == (25, date(2024, 3, 31), 90)
    ttm = one(rows, "ttm", "2024-06-29")
    assert (ttm.value, ttm.period_start, ttm.period_days) == (70, date(2023, 7, 2), 363)


def test_fiscal_year_change_is_read_by_dates() -> None:
    # A December filer moves to a June year end: a 10-KT covers Jan-Jun 2025,
    # then the new fiscal year starts in July. Quarters still abut by date.
    late = datetime(2025, 11, 1, tzinfo=UTC)
    rows = [
        *CAL_2024,
        fact("2025-01-01", "2025-03-31", 12, LATE),
        fact("2025-01-01", "2025-06-30", 25, late),  # transition period, six months
        fact("2025-07-01", "2025-09-30", 14, late),  # new fiscal year's Q1
    ]
    assert one(rows, "quarter", "2025-06-30", late).value == 13
    assert one(rows, "ttm", "2025-09-30", late).value == 25 + 12 + 13 + 14


def test_instants_pass_through() -> None:
    rows = [
        fact(None, "2024-12-31", 42, name="total_assets"),
        fact(None, "2025-03-31", 43, LATE, name="total_assets"),
    ]
    got = derive_statement_facts(rows, AS_OF)
    assert [(r.basis, r.value, r.period_start, r.period_days) for r in got] == [
        ("instant", 42, None, 0),
        ("instant", 43, None, 0),
    ]
    assert latest_by_basis(got)[("total_assets", "instant")].value == 43


def test_no_look_ahead_ttm_before_the_10k_is_known_never_uses_it() -> None:
    k_known = datetime(2025, 3, 1, tzinfo=UTC)
    rows = [*CAL_2024[:3], fact("2024-01-01", "2024-12-31", 70, k_known)]
    before = derive_statement_facts(rows, k_known.replace(day=1, month=2))
    assert all(r.period_end <= date(2024, 9, 30) for r in before)
    assert all(r.value is None for r in before if r.basis == "ttm")
    after = one(rows, "ttm", "2024-12-31", k_known)
    assert after.value == 70 and after.known_at == k_known


def test_no_look_ahead_later_facts_change_nothing_known_earlier() -> None:
    later = datetime(2026, 1, 1, tzinfo=UTC)
    future = [
        fact("2024-04-01", "2024-06-30", 999, later),  # a later direct Q2 would win
        fact("2025-01-01", "2025-03-31", 12, later),
        fact(None, "2025-03-31", 5, later, name="total_assets"),
    ]
    assert derive_statement_facts([*CAL_2024, *future], AS_OF) == derive_statement_facts(
        CAL_2024, AS_OF
    )
    assert all(r.known_at <= AS_OF for r in derive_statement_facts([*CAL_2024, *future], AS_OF))


def test_naive_at_is_refused() -> None:
    with pytest.raises(ValueError, match="timezone-aware"):
        derive_statement_facts(CAL_2024, datetime(2025, 5, 1))  # noqa: DTZ001


def test_subtracting_two_different_concepts_is_null() -> None:
    h1 = ReportedFact(
        "revenue", 25, date(2024, 1, 1), date(2024, 6, 30), 181, EARLY, "us-gaap:SalesRevenueNet"
    )
    q1 = ReportedFact(
        "revenue", 10, date(2024, 1, 1), date(2024, 3, 31), 90, EARLY, "us-gaap:Revenues"
    )
    q = one([q1, h1], "quarter", "2024-06-30")
    assert q.value is None and "different concepts" in (q.reason or "")
