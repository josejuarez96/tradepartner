"""#4102: a claim on a live holder's ticker is settled by the share counts
each security reported for itself, read only from filings known at the run.
A count filed after the run settles nothing: the ticker stays disputed (no
one's) until that filing is known, and the sessions before the claim never
change owner."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta

import duckdb

from tradepartner.config import Settings
from tradepartner.repair import store_resolver
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.schema import init_schema

NAVIENT, HOLDINGS = "0001593538", "0002152623"
OLD_COUNT_KNOWN = datetime(2026, 8, 7, 20, tzinfo=UTC)
LISTED = date(2026, 11, 2)
LISTING_KNOWN = datetime(2026, 11, 2, 21, tzinfo=UTC)
NEW_COUNT_KNOWN = datetime(2026, 11, 4, 21, tzinfo=UTC)


def _listing(conn: duckdb.DuckDBPyConnection, sid: str, valid_from: date, known: datetime) -> None:
    insert_row(
        conn,
        "listings",
        {
            "security_id": sid,
            "ticker": "NAVI",
            "exchange": "NASDAQ",
            "class_title": "Common stock, par value $.01 per share",
            "valid_from": valid_from,
            "known_at": known,
            "ingested_at": known,
            "source": "edgar",
            "provenance": "filing",
        },
    )


def _count(
    conn: duckdb.DuckDBPyConnection, sid: str, as_of: date, value: float, known: datetime
) -> None:
    insert_row(
        conn,
        "facts",
        {
            "security_id": sid,
            "fact_name": "shares_outstanding",
            "as_of_date": as_of,
            "value": value,
            "filing_accession": f"acc-{sid}-{as_of}",
            "known_at": known,
            "ingested_at": known,
            "source": "edgar",
            "provenance": "filing",
        },
    )


def _store(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
        _listing(conn, NAVIENT, date(2019, 11, 1), datetime(2019, 11, 1, 21, tzinfo=UTC))
        _listing(conn, HOLDINGS, LISTED, LISTING_KNOWN)
        _count(conn, NAVIENT, date(2026, 6, 30), 93783828, OLD_COUNT_KNOWN)
        _count(conn, HOLDINGS, date(2026, 9, 30), 92713474, NEW_COUNT_KNOWN)


def test_a_successors_count_settles_the_claim_only_once_known(settings: Settings) -> None:
    _store(settings)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        before = store_resolver(conn, NEW_COUNT_KNOWN - timedelta(seconds=1), settings)
        known = store_resolver(conn, NEW_COUNT_KNOWN, settings)
    # The successor's count is not filed yet: the claim is disputed.
    assert before.resolve("NAVI", LISTED) is None
    assert before.report.disputed_spans == 1
    assert before.report.unassigned == ("NAVI",)
    # Once it is, the successor holds NAVI from its first listing day.
    assert known.resolve("NAVI", LISTED) == HOLDINGS
    assert known.report.successor_spans == 1
    # The sessions before the claim are the old registrant's at both runs.
    for resolver in (before, known):
        assert resolver.resolve("NAVI", LISTED - timedelta(days=3)) == NAVIENT
