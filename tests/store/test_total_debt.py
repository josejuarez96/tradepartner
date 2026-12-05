"""Total debt as the sum of two stored balances (#3808): never the mixed tag."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import duckdb
import polars as pl
import pytest

from tradepartner.config import Settings
from tradepartner.store import schema
from tradepartner.store.db import insert_row
from tradepartner.store.total_debt import total_debt, total_debt_as_of

KNOWN = datetime(2021, 2, 26, 21, 30, tzinfo=UTC)
END = date(2020, 12, 31)


@pytest.fixture
def conn() -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    schema.init_schema(c)
    insert_row(
        c,
        "securities",
        {
            "security_id": "S1",
            "cik": "0000000001",
            "name": "S1 Inc",
            "benchmark": False,
            "known_at": datetime(2015, 1, 1, tzinfo=UTC),
            "ingested_at": datetime(2015, 1, 1, tzinfo=UTC),
            "source": "test",
            "provenance": "filing",
        },
    )
    return c


def _fact(
    c: duckdb.DuckDBPyConnection,
    name: str,
    value: float,
    *,
    known: datetime = KNOWN,
    accession: str = "A-1",
    tag: str | None = None,
) -> None:
    insert_row(
        c,
        "statement_facts",
        {
            "cik": "0000000001",
            "fact_name": name,
            "xbrl_tag": tag or f"us-gaap:{name}",
            "period_start": None,
            "period_end": END,
            "period_days": 0,
            "value": value,
            "unit": "USD",
            "form": "10-K",
            "filing_accession": accession,
            "basis": "reported",
            "comparative": False,
            "known_at": known,
            "ingested_at": known,
            "source": "test",
            "provenance": "filing",
        },
    )


def _t(
    c: duckdb.DuckDBPyConnection, at: datetime = datetime(2021, 6, 1, tzinfo=UTC)
) -> list[float]:
    return total_debt_as_of(c, at)["total_debt"].to_list()


def test_total_is_noncurrent_plus_current(conn: duckdb.DuckDBPyConnection) -> None:
    _fact(conn, "long_term_debt", 700.0)
    _fact(conn, "long_term_debt_current", 50.0)
    frame = total_debt_as_of(conn, datetime(2021, 6, 1, tzinfo=UTC))
    assert frame["total_debt"].to_list() == [750.0]
    assert frame["known_at"].to_list() == [KNOWN]


def test_a_filing_with_only_the_mixed_tag_yields_no_total(conn: duckdb.DuckDBPyConnection) -> None:
    """The mixed `LongTermDebt` tag is never stored under either name, and a
    mislabelled row of it is never summed or guessed: a lone balance gives no total."""
    _fact(conn, "long_term_debt", 800.0, tag="us-gaap:LongTermDebt")  # a hand-fed mixed value
    assert _t(conn) == []  # one balance alone is no total
    tags = Settings(_env_file=None).edgar.statement_tags
    assert "us-gaap:LongTermDebt" not in [t for ts in tags.values() for t in ts]


def test_a_missing_balance_is_never_a_zero(conn: duckdb.DuckDBPyConnection) -> None:
    _fact(conn, "long_term_debt_current", 50.0)
    assert _t(conn) == []


def test_two_filings_are_never_mixed(conn: duckdb.DuckDBPyConnection) -> None:
    _fact(conn, "long_term_debt", 700.0, accession="A-1")
    _fact(conn, "long_term_debt_current", 50.0, accession="A-2")
    assert _t(conn) == []


def test_no_look_ahead_the_total_waits_for_the_later_row(conn: duckdb.DuckDBPyConnection) -> None:
    """The current balance is accepted later than the noncurrent: before that
    instant there is no total, at it there is, and no row is read from the future."""
    late = datetime(2021, 3, 5, 12, 0, tzinfo=UTC)
    _fact(conn, "long_term_debt", 700.0)
    _fact(conn, "long_term_debt_current", 50.0, known=late)
    assert _t(conn, datetime(2021, 3, 5, 11, 59, tzinfo=UTC)) == []
    at = total_debt_as_of(conn, late)
    assert at["total_debt"].to_list() == [750.0]
    assert at["known_at"].to_list() == [late]


def test_a_duration_row_is_not_a_balance() -> None:
    frame = pl.DataFrame(
        {
            "security_id": ["S1", "S1"],
            "fact_name": ["long_term_debt", "long_term_debt_current"],
            "period_end": [END, END],
            "period_days": [0, 364],
            "filing_accession": ["A-1", "A-1"],
            "value": [700.0, 50.0],
            "known_at": [KNOWN, KNOWN],
        }
    )
    assert total_debt(frame).height == 0


def test_a_fallback_noncurrent_balance_totals_only_from_its_acceptance(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """#4122: a `long_term_debt` row stored from the parent total
    (`LongTermDebtAndCapitalLeaseObligations`) sums with the same filing's current
    balance, and the total is invisible one microsecond before its acceptance."""
    _fact(conn, "long_term_debt", 800.0, tag="us-gaap:LongTermDebtAndCapitalLeaseObligations")
    _fact(conn, "long_term_debt_current", 50.0, tag="us-gaap:LongTermDebtCurrent")
    assert _t(conn, KNOWN.replace(microsecond=0) - timedelta(microseconds=1)) == []
    assert _t(conn, KNOWN) == [850.0]
