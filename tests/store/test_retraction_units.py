"""Keyed store reads and per-CIK underived (DP4d, #4050; spec
`data-processing-v2.md` req 5 and req 6): a batch reads only its own CIKs, a
keyed read equals the full read filtered to those CIKs, and `underived_as_of`
takes each CIK's latest check across full `edgar` runs and `underived_checks`
rows."""

from __future__ import annotations

import tracemalloc
from collections.abc import Callable
from datetime import UTC, date, datetime, timedelta
from typing import Any

import duckdb
import pytest

from tradepartner.adapters.filings import FilingIndexEntry
from tradepartner.config import Settings
from tradepartner.store import filing_index, schema
from tradepartner.store.db import insert_row
from tradepartner.store.master import (
    MasterBuild,
    chain_candidates,
    stored_chain_candidates,
    stored_snapshot_history,
)
from tradepartner.store.retraction import (
    Underived,
    cik_of,
    record_underived,
    record_underived_checks,
    security_ids_of,
    stored_underived,
    underived_as_of,
)

KNOWN = datetime(2020, 8, 10, 20, 30, tzinfo=UTC)
A, B, C, D = (f"{n:010d}" for n in (11, 22, 33, 44))


def _common(known: datetime = KNOWN, provenance: str = "filing") -> dict[str, Any]:
    return {"known_at": known, "ingested_at": known, "source": "edgar", "provenance": provenance}


def _security(sid: str, known: datetime = KNOWN) -> dict[str, Any]:
    return {"security_id": sid, "cik": cik_of(sid), "name": "Co", "benchmark": False} | _common(
        known
    )


def _listing(
    sid: str,
    ticker: str,
    valid_from: date = date(2020, 8, 10),
    *,
    exchange: str = "NYSE",
    known: datetime = KNOWN,
    provenance: str = "filing",
) -> dict[str, Any]:
    return {
        "security_id": sid,
        "ticker": ticker,
        "exchange": exchange,
        "class_title": "Common Stock",
        "valid_from": valid_from,
    } | _common(known, provenance)


#: Per CIK, its primary, a class and a successor id, each with a listing.
def _ids(cik: str) -> tuple[str, str, str]:
    return cik, f"{cik}:class-b", f"{cik}@2021-03-01"


def _store(ciks: tuple[str, ...] = (A, B, C, D)) -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    for n, cik in enumerate(ciks):
        for k, sid in enumerate(_ids(cik)):
            insert_row(conn, "securities", _security(sid))
            insert_row(conn, "listings", _listing(sid, f"T{n}{k}"))
        # A snapshot row and a sighting, for the snapshot history.
        fetched = KNOWN + timedelta(days=n + 1)
        snap = _listing(cik, f"S{n}", known=fetched, provenance="snapshot")
        insert_row(conn, "listings", snap)
        conn.execute(
            "INSERT INTO snapshot_sightings VALUES (?, ?, 'NYSE', ?, ?)",
            [cik, f"P{n}", fetched, fetched],
        )
    return conn


def _run(
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    finished: datetime,
    found: list[Underived],
    *,
    source: str = "edgar",
) -> None:
    insert_row(
        conn,
        "ingestion_runs",
        {
            "run_id": run_id,
            "started_at": finished - timedelta(minutes=5),
            "finished_at": finished,
            "status": "ok",
            "source": source,
            "mode": "session",
            "rows_added": 0,
            "chunk_cursor": None,
            "message": None,
        },
    )
    record_underived(conn, run_id, finished, found)


def _batch(
    conn: duckdb.DuckDBPyConnection,
    run_id: str,
    at: datetime,
    ciks: tuple[str, ...],
    found: list[Underived],
) -> None:
    """A data-processing-v2 batch: its own run row, its underived rows and
    one check row per covered CIK."""
    _run(conn, run_id, at, found, source="edgar_units")
    record_underived_checks(conn, run_id, at, ciks)


def _sec(sid: str) -> Underived:
    return Underived("securities", _security(sid))


def _lst(sid: str, ticker: str) -> Underived:
    return Underived("listings", _listing(sid, ticker))


def _keys(frame: Any) -> set[tuple[str, str]]:
    return {(r["security_id"], r["run_id"]) for r in frame.iter_rows(named=True)}


# --- per-CIK underived ---------------------------------------------------------------


T1, T2, T3, T4 = (datetime(2026, 12, d, 23, tzinfo=UTC) for d in (1, 2, 3, 4))


def _history() -> duckdb.DuckDBPyConnection:
    """R1 (full, T1) finds A's class and B's successor; batch U1 (T2) checks
    A and C, finding nothing for A (A's coverage moves on) and C's class;
    batch U2 (T3) checks B and finds B's class; R2 (full, T4) finds only D's
    class."""
    conn = _store()
    _run(conn, "R1", T1, [_sec(f"{A}:class-b"), _lst(f"{B}@2021-03-01", "T12")])
    _batch(conn, "U1", T2, (A, C), [_sec(f"{C}:class-b")])
    _batch(conn, "U2", T3, (B,), [_lst(f"{B}:class-b", "T11")])
    _run(conn, "R2", T4, [_sec(f"{D}:class-b")])
    return conn


@pytest.mark.parametrize(
    ("t", "expected"),
    [
        (T1 - timedelta(seconds=1), set()),
        (T1, {(f"{A}:class-b", "R1"), (f"{B}@2021-03-01", "R1")}),
        (T2 - timedelta(seconds=1), {(f"{A}:class-b", "R1"), (f"{B}@2021-03-01", "R1")}),
        # A's batch found nothing: its R1 row is gone though A has no row now.
        (T2, {(f"{B}@2021-03-01", "R1"), (f"{C}:class-b", "U1")}),
        (T3, {(f"{B}:class-b", "U2"), (f"{C}:class-b", "U1")}),
        (T4 - timedelta(seconds=1), {(f"{B}:class-b", "U2"), (f"{C}:class-b", "U1")}),
        # A later full run supersedes every older batch check.
        (T4, {(f"{D}:class-b", "R2")}),
        (T4 + timedelta(days=30), {(f"{D}:class-b", "R2")}),
    ],
)
def test_underived_as_of_takes_each_ciks_latest_check(
    t: datetime, expected: set[tuple[str, str]]
) -> None:
    assert _keys(underived_as_of(_history(), t)) == expected


def test_a_batch_after_the_last_full_run_overrides_only_its_own_ciks() -> None:
    conn = _history()
    t5 = T4 + timedelta(days=1)
    _batch(conn, "U3", t5, (D,), [])  # D's class is derived again
    _batch(conn, "U4", t5 + timedelta(hours=1), (A,), [_sec(A)])
    assert _keys(underived_as_of(conn, t5)) == set()
    assert _keys(underived_as_of(conn, t5 + timedelta(hours=1))) == {(A, "U4")}
    assert _keys(underived_as_of(conn, T4)) == {(f"{D}:class-b", "R2")}  # the past is unchanged


def test_a_check_row_at_the_full_runs_instant_wins() -> None:
    conn = _store()
    _run(conn, "R1", T1, [_sec(f"{A}:class-b")])
    _batch(conn, "U1", T1, (A,), [])
    assert _keys(underived_as_of(conn, T1)) == set()


def test_a_row_no_longer_live_is_dropped_whatever_its_check() -> None:
    conn = _history()
    insert_row(conn, "securities", _security(f"{C}:class-b", T3) | {"retracted": True})
    assert _keys(underived_as_of(conn, T3 - timedelta(seconds=1))) == {
        (f"{B}@2021-03-01", "R1"),
        (f"{C}:class-b", "U1"),
    }
    assert _keys(underived_as_of(conn, T3)) == {(f"{B}:class-b", "U2")}


def test_without_checks_it_reads_the_latest_run_as_before() -> None:
    conn = _store()
    _run(conn, "R1", T1, [_sec(f"{A}:class-b")])
    _run(conn, "R2", T2, [_sec(f"{B}:class-b")])
    assert _keys(underived_as_of(conn, T1)) == {(f"{A}:class-b", "R1")}
    assert _keys(underived_as_of(conn, T2)) == {(f"{B}:class-b", "R2")}
    conn.execute("DROP TABLE underived_checks")  # a read-only version-50 store
    assert _keys(underived_as_of(conn, T2)) == {(f"{B}:class-b", "R2")}


def test_record_underived_checks_is_append_only_and_idempotent() -> None:
    conn = _store()
    assert record_underived_checks(conn, "U1", T1, [B, A, A]) == 2
    record_underived_checks(conn, "U1", T1, [A])
    assert conn.execute("SELECT run_id, cik FROM underived_checks ORDER BY cik").fetchall() == [
        ("U1", A),
        ("U1", B),
    ]
    with pytest.raises(ValueError):
        record_underived_checks(conn, "U2", datetime(2026, 1, 1), [A])  # noqa: DTZ001


# --- keyed reads equal the filtered full reads ----------------------------------------


GRID = (KNOWN - timedelta(days=1), KNOWN, KNOWN + timedelta(days=2), T1, T2, T3, T4 + timedelta(1))
SUBSETS: tuple[frozenset[str], ...] = (
    frozenset(),
    frozenset({A}),
    frozenset({B, D}),
    frozenset({A, B, C, D}),
    frozenset({"0000000099"}),
)


@pytest.mark.parametrize("ciks", SUBSETS)
def test_keyed_underived_as_of_equals_the_filtered_full_read(ciks: frozenset[str]) -> None:
    conn = _history()
    for t in GRID:
        full = underived_as_of(conn, t)
        keyed = underived_as_of(conn, t, ciks)
        expected = [r for r in full.iter_rows(named=True) if cik_of(r["security_id"]) in ciks]
        assert keyed.to_dicts() == expected


@pytest.mark.parametrize("ciks", SUBSETS)
def test_keyed_snapshot_history_equals_the_filtered_full_read(ciks: frozenset[str]) -> None:
    conn = _store()
    for t in GRID:
        full = stored_snapshot_history(conn, t)
        assert stored_snapshot_history(conn, t, ciks) == tuple(e for e in full if e.cik in ciks)
    assert any(stored_snapshot_history(conn, T1, {A}))


def _partial_build(ciks: tuple[str, ...]) -> MasterBuild:
    """A build that derives each CIK's primary and class but not its
    successor, nor the class's listing."""
    securities = tuple(_security(sid) for cik in ciks for sid in _ids(cik)[:2])
    every = (A, B, C, D)
    listings = tuple(_listing(cik, f"T{every.index(cik)}0") for cik in ciks)
    return MasterBuild(securities, listings, (), (), filename_enabled=False)


@pytest.mark.parametrize("ciks", SUBSETS)
def test_keyed_stored_underived_equals_the_filtered_full_read(ciks: frozenset[str]) -> None:
    conn = _store()
    build = _partial_build((A, B, C, D))
    full = stored_underived(conn, build, T1)
    keyed = stored_underived(conn, build, T1, ciks=ciks)
    assert keyed == tuple(u for u in full if cik_of(u.row["security_id"]) in ciks)
    assert security_ids_of(conn, ciks, T1) == sorted(
        sid for cik in ciks if cik in (A, B, C, D) for sid in _ids(cik)
    )


def test_master_retract_proposes_the_same_rows_judged_per_batch() -> None:
    """A batch judges its own CIKs against a build of its own CIKs; the union
    over the batches is exactly what the full judgement (`master-retract`'s
    `stored_underived` call, unchanged) proposes."""
    conn = _store()
    full = stored_underived(conn, _partial_build((A, B, C, D)), T1, frozenset({D}))
    assert full  # the fixture has underived rows to propose
    batched: list[Underived] = []
    for batch in ((A, C), (B,), (D,)):
        build = _partial_build(batch)
        batched.extend(stored_underived(conn, build, T1, frozenset({D}), ciks=batch))
    order: Callable[[Underived], tuple[str, ...]] = lambda u: (u.table, *map(str, u.key))  # noqa: E731
    assert sorted(batched, key=order) == sorted(full, key=order)


def _peak(read: Callable[[], object]) -> int:
    tracemalloc.start()
    try:
        read()
        return tracemalloc.get_traced_memory()[1]
    finally:
        tracemalloc.stop()


def _grow(conn: duckdb.DuckDBPyConnection, n: int) -> None:
    """Add `n` other CIKs, each with securities, listings, sightings and
    underived rows on a full run, in bulk SQL."""
    conn.execute(
        """
        INSERT INTO securities BY NAME
        SELECT lpad((1000 + i)::VARCHAR, 10, '0') AS security_id,
               lpad((1000 + i)::VARCHAR, 10, '0') AS cik, 'Co' AS name, FALSE AS benchmark,
               $k AS known_at, $k AS ingested_at, 'edgar' AS source, 'filing' AS provenance
        FROM range($n) r(i)
        """,
        {"k": KNOWN, "n": n},
    )
    conn.execute(
        """
        INSERT INTO listings BY NAME
        SELECT lpad((1000 + i)::VARCHAR, 10, '0') AS security_id, p || i AS ticker,
               'NYSE' AS exchange, 'Common Stock' AS class_title, DATE '2020-08-10' AS valid_from,
               $k AS known_at, $k AS ingested_at, 'edgar' AS source, p AS provenance
        FROM range($n) r(i), (VALUES ('filing'), ('snapshot')) v(p)
        """,
        {"k": KNOWN, "n": n},
    )
    conn.execute(
        """
        INSERT INTO snapshot_sightings
        SELECT lpad((1000 + i)::VARCHAR, 10, '0'), 'Y' || i, 'NYSE', $k, $k FROM range($n) r(i)
        """,
        {"k": KNOWN, "n": n},
    )
    conn.execute(
        """
        INSERT INTO master_underived
        SELECT 'R1', $t, 'securities', lpad((1000 + i)::VARCHAR, 10, '0'),
               NULL, NULL, NULL, $k FROM range($n) r(i)
        """,
        {"t": T1, "k": KNOWN, "n": n},
    )


def test_a_keyed_read_is_flat_in_store_size() -> None:
    """The Python heap a keyed read takes does not grow with the rows of
    other CIKs (the whole-table reads it replaces grew linearly). DuckDB's own
    memory is capped by its `memory_limit` (req 12), not measured here."""
    build = _partial_build((A,))

    def reads(conn: duckdb.DuckDBPyConnection) -> Callable[[], object]:
        return lambda: (
            stored_snapshot_history(conn, T2, {A}),
            underived_as_of(conn, T2, {A}),
            stored_underived(conn, build, T2, ciks={A}),
        )

    peaks = []
    for extra in (200, 1600):
        conn = _history()
        _grow(conn, extra)
        reads(conn)()  # warm caches (column types, prepared plans)
        peaks.append(_peak(reads(conn)))
    small, large = peaks
    assert large <= small * 1.25 + 64_000, peaks
    # The full reads do grow: the check is not vacuous.
    conn = _history()
    _grow(conn, 1600)
    stored_snapshot_history(conn, T2)
    assert _peak(lambda: stored_snapshot_history(conn, T2)) > 2 * small


# --- chain candidates from stored rows -------------------------------------------------


class _Index:
    """The one source method `chain_candidates` reads."""

    def __init__(self, entries: list[FilingIndexEntry]) -> None:
        self._entries = entries

    def filing_index_for_forms(self, forms: Any) -> list[FilingIndexEntry]:
        return [e for e in self._entries if e.form in forms]


def test_stored_chain_candidates_equal_the_in_memory_ones() -> None:
    """Over a store holding a build's rows, the stored read names the same
    candidates the in-memory build does: a successor whose first listing
    reuses a predecessor's ticker 5 sessions after its Form 25, one outside
    the window, and an unrelated filer."""
    pred, succ, late, other = A, B, C, D
    evidence = datetime(2021, 3, 1, 21, tzinfo=UTC)
    securities = tuple(_security(cik) for cik in (pred, succ, late, other))
    listings = (
        _listing(pred, "XYZ", date(2015, 1, 5)),
        _listing(succ, "XYZ", date(2021, 3, 8)),
        _listing(late, "OLD", date(2010, 1, 4)),
        _listing(late, "XYZ", date(2022, 6, 1)),
        _listing(other, "QQQ", date(2021, 3, 8)),
    )
    delisting = {
        "security_id": pred,
        "form": "25-NSE",
        "class_title": "Common Stock",
        "exchange": "NYSE",
        "filed_at": evidence - timedelta(days=12),
        "effective_on": date(2021, 3, 1),
    } | _common(evidence - timedelta(days=12))
    entries = [
        FilingIndexEntry(cik, "Co", "8-K12B", f"{cik}-21-000001", evidence)
        # The predecessor filed one too: its own Form 25 must still be read.
        for cik in (pred, succ, late, other)
    ]
    conn = duckdb.connect(":memory:")
    schema.init_schema(conn)
    for row in securities:
        insert_row(conn, "securities", row)
    for row in listings:
        insert_row(conn, "listings", row)
    insert_row(conn, "delistings", delisting)
    filing_index.insert_listings(
        conn,
        [
            filing_index.Listing(
                e.cik, e.accession, e.form, "Co", evidence.date(), evidence, evidence.date(), True
            )
            for e in entries
        ],
        evidence + timedelta(days=1),
    )
    settings = Settings(_env_file=None)
    build = MasterBuild(securities, listings, (), (), filename_enabled=False)
    expected = chain_candidates(_Index(entries), settings, build, delistings=[delisting])  # type: ignore[arg-type]
    assert [c.successor_id for c in expected] == [succ]
    at = datetime(2026, 12, 1, tzinfo=UTC)
    assert stored_chain_candidates(conn, settings, at) == expected
    # Known before the evidence was, nothing is a candidate.
    assert stored_chain_candidates(conn, settings, evidence - timedelta(seconds=1)) == ()
    with pytest.raises(TypeError):
        stored_chain_candidates(conn, settings, date(2026, 1, 1))  # type: ignore[arg-type]
