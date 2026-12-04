"""Statement coverage by year (#3792): counts at a year end, known-at only."""

from __future__ import annotations

from datetime import UTC, date, datetime

import duckdb
import pytest

from tradepartner.store import schema
from tradepartner.store.statement_coverage import coverage_by_year, render


@pytest.fixture
def fixture_store() -> duckdb.DuckDBPyConnection:
    """An empty in-memory store with the schema applied (no fixture universe)."""
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    return conn


_INSERT = (
    "INSERT INTO statement_facts VALUES (?, ?, ?, ?, ?, ?, 1.0, 'USD', '10-K', ?, 'reported', "
    "FALSE, ?, ?, 'edgar', 'filing')"
)


def _row(conn: duckdb.DuckDBPyConnection, cik: str, name: str, end: date, known: datetime) -> None:
    days = 0 if name == "cash" else 364
    start = None if days == 0 else date(end.year - 1, end.month, end.day)
    conn.execute(
        _INSERT,
        [cik, name, f"us-gaap:{name}", start, end, days, f"A-{cik}-{name}-{end}", known, known],
    )


def test_coverage_counts_each_name_at_the_year_end(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    ten_k = datetime(2021, 2, 26, 21, 30, tzinfo=UTC)
    for cik in ("0000000001", "0000000002"):
        _row(fixture_store, cik, "revenue", date(2020, 12, 31), ten_k)
    _row(fixture_store, "0000000001", "operating_income", date(2020, 12, 31), ten_k)
    _row(fixture_store, "0000000001", "cash", date(2020, 12, 31), ten_k)
    rows = coverage_by_year(
        fixture_store, ["operating_income", "cash", "capex"], [2021], max_age_days=400
    )
    assert rows[0].cohort == 2 and rows[0].held == {"operating_income": 1, "cash": 1, "capex": 0}
    assert "operating_income: 2021=1/2 (50%)" in render(rows, ["operating_income"])


def test_no_look_ahead_a_fact_accepted_after_the_year_end_does_not_count(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """FY2020's 10-K was accepted 2021-02-26: at 2020-12-31 it is not known, so
    the 2020 cohort is empty, while at 2021-12-31 it is."""
    ten_k = datetime(2021, 2, 26, 21, 30, tzinfo=UTC)
    _row(fixture_store, "0000000001", "revenue", date(2020, 12, 31), ten_k)
    _row(fixture_store, "0000000001", "operating_income", date(2020, 12, 31), ten_k)
    by_year = {
        r.year: r
        for r in coverage_by_year(
            fixture_store, ["operating_income"], [2020, 2021], max_age_days=400
        )
    }
    assert by_year[2020].cohort == 0 and by_year[2020].held == {"operating_income": 0}
    assert by_year[2021].held == {"operating_income": 1}


def test_a_stale_fact_does_not_count_and_events_read_at_their_own_date(
    fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _row(
        fixture_store,
        "0000000001",
        "operating_income",
        date(2019, 12, 31),
        datetime(2020, 2, 20, tzinfo=UTC),
    )
    _row(
        fixture_store,
        "0000000001",
        "operating_income",
        date(2021, 12, 31),
        datetime(2022, 2, 20, tzinfo=UTC),
    )
    events = [("0000000001", date(2021, 6, 1)), ("0000000001", date(2022, 3, 1))]
    rows = coverage_by_year(
        fixture_store, ["operating_income"], [2021, 2022], max_age_days=400, events=events
    )
    assert [(r.year, r.cohort, r.held["operating_income"]) for r in rows] == [
        (2021, 0 + 1, 0),
        (2022, 1, 1),
    ]
