"""#3343: chain-aware reads pre-filter the scan, outputs unchanged.

A scoped read on the chained path now also filters the stored `security_id`
(ids plus their predecessors) so the filter can push into the table scan. The
oracle for "unchanged" is the unscoped read (no id filter at all) restricted in
Python to the same ids. #4026: the forked-predecessor warning logs once per
`(t, fork set)` per process, and bars on a hidden fork successor stay hidden
until its first own listing.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta
from itertools import combinations

import duckdb
import polars as pl
import pytest

from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.store import asof
from tradepartner.store.asof import (
    LiveChains,
    adjusted_prices_as_of,
    facts_as_of,
    listings_as_of,
    live_actions_as_of,
    live_chains,
    price_jumps_as_of,
    prices_as_of,
)
from tradepartner.store.db import insert_row
from tradepartner.store.delistings import _bars_by_security

LATE = datetime(2021, 1, 4, 21, 0, tzinfo=UTC)
MID = datetime(2020, 4, 1, 21, 0, tzinfo=UTC)
LOGGER = "tradepartner.store.asof"
PRED, SUCC, SUCC2 = "0001000010", "0001000011", "0001000099"
FORK_AT = datetime(2020, 6, 1, 20, 30, tzinfo=UTC)


def _id_sets(conn: duckdb.DuckDBPyConnection, t: datetime) -> list[list[str]]:
    """Single ids, every pair, a predecessor with a stranger, and the empty set."""
    pairs = live_chains(conn, t)
    ids = sorted({sid for pair in pairs for sid in pair})
    sets: list[list[str]] = [[sid] for sid in ids]
    sets += [list(c) for c in combinations(ids, 2)]
    sets += [[pairs[0][0], "NOPE"], ["NOPE"], ids, []]
    return sets


def _restrict(frame: pl.DataFrame, ids: list[str]) -> pl.DataFrame:
    return frame.filter(pl.col("security_id").is_in(ids))


@pytest.mark.parametrize("t", [MID, LATE])
def test_scoped_chained_reads_equal_the_unscoped_read_restricted(
    chain_fixture_store: duckdb.DuckDBPyConnection, t: datetime
) -> None:
    conn = chain_fixture_store
    settings = Settings(_env_file=None)
    assert live_chains(conn, t)  # the chained path is the one under test
    whole = {
        "prices": prices_as_of(conn, t),
        "actions": live_actions_as_of(conn, t),
        "facts": facts_as_of(conn, t),
        "adjusted": adjusted_prices_as_of(conn, t, include_dividends=True, settings=settings),
        "jumps": price_jumps_as_of(conn, t, settings=settings),
    }
    for ids in _id_sets(conn, t):
        scoped = {
            "prices": prices_as_of(conn, t, ids),
            "actions": live_actions_as_of(conn, t, ids),
            "facts": facts_as_of(conn, t, ids),
            "adjusted": adjusted_prices_as_of(
                conn, t, ids, include_dividends=True, settings=settings
            ),
            "jumps": price_jumps_as_of(conn, t, ids, settings=settings),
        }
        for name, frame in scoped.items():
            expected = _restrict(whole[name], ids)
            assert frame.equals(expected), (name, ids)


def test_the_prefilter_names_the_predecessors_of_the_ids(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    chains = LiveChains({PRED: SUCC})
    params: list[object] = []
    sql = asof._chained_security_filter([SUCC, "X"], params, chains, "b")
    assert params == [SUCC, "X", PRED, SUCC, "X"]
    assert "b.security_id IN" in sql and "COALESCE" in sql
    assert asof._chained_security_filter(None, [], chains) == ""
    assert asof._chained_security_filter([], [], chains) == "AND FALSE"


def test_live_chains_handovers_equal_the_unscoped_listings_derivation(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    """`_live_chains_at` reads only the chained ids' listings; the hand-over
    days equal the ones derived from every listing."""
    conn = chain_fixture_store
    new = asof._live_chains_at(conn, LATE)
    listings = listings_as_of(conn, LATE)
    expected: dict[str, date] = {}
    for pred, succ in live_chains(conn, LATE):
        prow = listings.filter(pl.col("security_id") == pred).to_dicts()
        srow = listings.filter(pl.col("security_id") == succ).to_dicts()
        if not prow or not srow:
            continue
        last = max(prow, key=lambda r: r["valid_from"])
        hit = [
            r["valid_from"]
            for r in srow
            if r["ticker"] == last["ticker"] and r["exchange"] == last["exchange"]
        ]
        if hit:
            expected[succ] = min(hit)
    assert new.handovers == expected
    assert new.pairs == dict(live_chains(conn, LATE))


def test_bars_by_security_equals_the_append_loop() -> None:
    frame = pl.DataFrame(
        {
            "security_id": ["B", "A", "B", "A", "C"],
            "session": [date(2020, 1, d) for d in (6, 2, 3, 1, 7)],
        }
    )
    old: dict[str, list[date]] = {}
    for sid, session in frame.iter_rows():
        old.setdefault(sid, []).append(session)
    new = _bars_by_security(frame)
    assert dict(new) == old
    assert new["MISSING"] == []
    assert _bars_by_security(frame.clear()) == {}


# --- #4026 -------------------------------------------------------------------


def _chain(pred: str, succ: str, known_at: datetime) -> dict[str, object]:
    return {
        "predecessor_id": pred,
        "successor_id": succ,
        "evidence_accession": f"{succ}-24-000001",
        "evidence_form": "8-K12B",
        "retracted": False,
        "withdrawn_known_at": None,
        "known_at": known_at,
        "ingested_at": known_at,
        "source": "edgar",
        "provenance": "filing",
    }


def _bar(security_id: str, session: date) -> dict[str, object]:
    stamp = session_close(session)
    return {
        "security_id": security_id,
        "session": session,
        "open": 5.0,
        "high": 5.0,
        "low": 5.0,
        "close": 5.0,
        "volume": 1000,
        "known_at": stamp,
        "ingested_at": stamp,
        "source": "alpaca",
        "provenance": "bar",
    }


@pytest.fixture(autouse=True)
def _fresh_warning_memo() -> None:
    asof._WARNED_FORKS.clear()


def test_the_fork_warning_logs_once_per_t_and_fork_set(
    chain_fixture_store: duckdb.DuckDBPyConnection, caplog: pytest.LogCaptureFixture
) -> None:
    conn = chain_fixture_store
    insert_row(conn, "successor_chains", _chain(PRED, SUCC2, FORK_AT))
    at = FORK_AT + timedelta(hours=1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        for _ in range(3):
            prices_as_of(conn, at)
            live_actions_as_of(conn, at)
        assert len([r for r in caplog.records if r.name == LOGGER]) == 1
        prices_as_of(conn, at + timedelta(hours=1))  # a new t warns again
        assert len([r for r in caplog.records if r.name == LOGGER]) == 2


def test_bars_on_a_hidden_fork_successor_stay_hidden_until_its_first_own_listing(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    conn = chain_fixture_store
    insert_row(conn, "successor_chains", _chain(PRED, SUCC2, FORK_AT))
    sessions = [date(2020, 6, d) for d in (2, 3, 4, 5, 8)]
    for session in sessions:
        insert_row(conn, "prices_daily", _bar(SUCC2, session))
    at = session_close(sessions[-1]) + timedelta(hours=1)

    def seen(read_at: datetime) -> list[date]:
        frame = prices_as_of(conn, read_at)
        return frame.filter(pl.col("security_id") == SUCC2)["session"].to_list()

    assert seen(at) == []  # no own listing known: every bar hidden
    listed = session_close(sessions[-1]) + timedelta(minutes=30)
    insert_row(
        conn,
        "listings",
        {
            "security_id": SUCC2,
            "ticker": "FRKB",
            "exchange": "NYSE",
            "class_title": "Common Stock",
            "valid_from": sessions[2],
            "known_at": listed,
            "ingested_at": listed,
            "source": "edgar",
            "provenance": "snapshot_static",
            "retracted": False,
        },
    )
    assert seen(at) == sessions[2:]  # from its first own listing, not before
    assert seen(listed - timedelta(minutes=1)) == []  # the listing is not known yet
    assert PRED in set(prices_as_of(conn, at)["security_id"].to_list())
