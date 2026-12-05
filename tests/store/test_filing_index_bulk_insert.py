"""#4011: `insert_listings` reads each key's latest stored row in one query and
writes its rows in one statement, with the outcomes of the per-listing path."""

from __future__ import annotations

from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb

from tradepartner.store import filing_index as fi
from tradepartner.store import schema

T0 = datetime(2026, 3, 5, 23, tzinfo=UTC)
ACCEPTED = datetime(2026, 3, 2, 21, tzinfo=UTC)


def _l(
    c: int,
    a: int,
    *,
    name: str = "Co",
    filed: date = date(2026, 3, 2),
    listed: date = date(2026, 3, 3),
    daily: bool = True,
    accepted: datetime = ACCEPTED,
    form: str = "10-K",
) -> fi.Listing:
    return fi.Listing(
        f"{c:010d}", f"{c:010d}-26-{a:06d}", form, name, filed, accepted, listed, daily, a
    )


def _store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    conn.execute("SET TimeZone='UTC'")
    fi.insert_listings(conn, [_l(c, a) for c in range(6) for a in range(5)], T0)
    # a stored revision, so some keys have two rows
    fi.insert_listings(
        conn, [_l(1, 1, filed=date(2026, 3, 3), listed=date(2026, 3, 4))], T0 + timedelta(hours=1)
    )
    return conn


def _batch() -> list[fi.Listing]:
    return [
        _l(0, 0),  # unchanged
        _l(0, 1, filed=date(2026, 3, 3), listed=date(2026, 3, 4)),  # revised
        _l(1, 1, filed=date(2026, 3, 5), listed=date(2026, 3, 6)),  # revised again
        _l(2, 2, name="Other"),  # identity change, counted and not written
        _l(3, 3, listed=date(2026, 3, 2)),  # stale (earlier listing)
        _l(3, 4, filed=date(2026, 3, 3), listed=date(2026, 3, 3), daily=False),  # tie, not daily
        _l(9, 0),  # new
        _l(9, 0, listed=date(2026, 3, 4), daily=False),  # new, duplicate candidate
        _l(9, 1),  # new
        _l(4, 0, filed=date(2026, 3, 3), listed=date(2026, 3, 4)),  # revised
        _l(4, 0, filed=date(2026, 3, 3), listed=date(2026, 3, 5)),  # same key, later listing
    ]


def _per_listing(
    conn: duckdb.DuckDBPyConnection, listings: list[fi.Listing], at: datetime
) -> fi.InsertCounts:
    """The path before #4011: one scan of the table per key, one INSERT per row."""
    grouped: dict[tuple[str, str], list[fi.Listing]] = {}
    for listing in listings:
        grouped.setdefault((listing.cik, listing.accession), []).append(listing)
    totals = [0, 0, 0, 0]
    conn.execute("BEGIN")
    for (cik, accession), candidates in grouped.items():
        latest = conn.execute(
            f"SELECT {fi._SELECT} FROM filing_index WHERE cik = ? AND accession = ? "
            "ORDER BY known_at DESC LIMIT 1",
            [cik, accession],
        ).fetchone()
        inserts: list[tuple[Any, ...]] = []
        counts = fi._insert_accession(
            fi.FilingRow(*latest) if latest else None, candidates, at, inserts
        )
        for row in inserts:
            conn.execute(
                "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, "
                "accepted_at, listed_on, known_at, ingested_at, list_position, source, "
                "provenance) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 'edgar', 'filing')",
                list(row),
            )
        for i, n in enumerate((counts.added, counts.revised, counts.changed, counts.stale)):
            totals[i] += n
    conn.execute("COMMIT")
    return fi.InsertCounts(*totals)


def _dump(conn: duckdb.DuckDBPyConnection) -> list[tuple[Any, ...]]:
    return conn.execute("SELECT * FROM filing_index ORDER BY cik, accession, known_at").fetchall()


def test_bulk_insert_equals_the_per_listing_path() -> None:
    old_conn, new_conn = _store(), _store()
    at = T0 + timedelta(days=2)
    expected = _per_listing(old_conn, _batch(), at)
    assert fi.insert_listings(new_conn, _batch(), at) == expected
    assert _dump(new_conn) == _dump(old_conn)
    assert (expected.added, expected.revised, expected.changed, expected.stale) != (0, 0, 0, 0)
    assert expected.added and expected.revised and expected.changed and expected.stale


def test_a_revision_keeps_its_own_known_at() -> None:
    conn = _store()
    at = T0 + timedelta(days=2)
    fi.insert_listings(conn, [_l(0, 1, filed=date(2026, 3, 3), listed=date(2026, 3, 4))], at)
    rows = conn.execute(
        "SELECT known_at FROM filing_index WHERE cik = ? AND accession = ? ORDER BY known_at",
        [f"{0:010d}", f"{0:010d}-26-{1:06d}"],
    ).fetchall()
    assert [r[0] for r in rows] == [ACCEPTED, at]  # first-known stays; the revision is at the clock
    first = fi.first_known(conn, at - timedelta(days=1))
    assert all(r.known_at <= at - timedelta(days=1) for r in first)


def test_it_scans_the_table_once_for_all_keys() -> None:
    conn = _store()

    class Counting:
        scans = 0

        def execute(self, sql: str, params: Any = None) -> Any:
            if "FROM filing_index" in sql:
                Counting.scans += 1
            return conn.execute(sql, params or [])

        def __getattr__(self, name: str) -> Any:
            return getattr(conn, name)

    fi.insert_listings(Counting(), _batch(), T0 + timedelta(days=2))  # type: ignore[arg-type]
    assert Counting.scans == 1
