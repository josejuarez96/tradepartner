"""The reviewed-list gate on the dividend-including as-of reads (#3015).

`adjusted_prices_as_of(..., dividend_reviews=...)` and `dropped_dividends_as_of(...,
dividend_reviews=...)` class the read's live dividend rows at `t` with
`store.dividend_reviews.equal_amount_groups`, as health's `duplicate_dividends` and the
paper reconciliation do: a listed `duplicate` not yet repaired applies once (its retract
id is skipped), a listed `distinct` or `unresolved` pair applies as stored, and every
identity of a `violation` group is left unapplied and reported as
`unexplained_duplicate`, never summed. Without the keyword every live row applies, as
before. Each scenario runs on a schema-only store so its numbers are exact.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime

import duckdb
import polars as pl
import pytest

from tradepartner.store import schema
from tradepartner.store.asof import (
    UNEXPLAINED_DUPLICATE,
    adjusted_prices_as_of,
    dropped_dividends_as_of,
)
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.dividend_reviews import ReviewedGroup, Verdict

SID = "SEC_X"
CLEAN = "SEC_CLEAN"
#: 2021-01-04 .. 2021-01-15 are all XNYS sessions (no holiday in that span).
SESSIONS = [date(2021, 1, d) for d in (4, 5, 6, 7, 8, 11, 12, 13, 14, 15)]
EX = date(2021, 1, 11)
KNOWN = datetime(2021, 1, 8, 21, tzinfo=UTC)
T = datetime(2021, 1, 15, 22, tzinfo=UTC)
#: A bar before the ex-date: 100 raw, times one 1.0-on-100 factor per applied row.
BEFORE = date(2021, 1, 8)


@pytest.fixture
def store() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    for sid in (SID, CLEAN):
        for session in SESSIONS:
            known_at = datetime(session.year, session.month, session.day, 21, tzinfo=UTC)
            insert_row(
                conn,
                "prices_daily",
                {
                    "security_id": sid,
                    "session": session,
                    "open": 100.0,
                    "high": 100.0,
                    "low": 100.0,
                    "close": 100.0,
                    "volume": 1000,
                    "known_at": known_at,
                    "ingested_at": known_at,
                    "source": "test",
                    "provenance": "bar",
                },
            )
    try:
        yield conn
    finally:
        conn.close()


def _dividend(
    conn: duckdb.DuckDBPyConnection,
    action_id: str,
    *,
    sid: str = SID,
    amount: float = 1.0,
    known_at: datetime = KNOWN,
) -> None:
    insert_row(
        conn,
        "corporate_actions",
        {
            "security_id": sid,
            "action_type": "dividend",
            "ex_date": EX,
            "ratio_or_amount": amount,
            "source_action_id": action_id,
            "cancelled": False,
            "known_at": known_at,
            "ingested_at": known_at,
            "source": "test",
            "provenance": "action",
        },
    )


def _listed(verdict: Verdict, retract: str = "") -> ReviewedGroup:
    return ReviewedGroup(
        security_id=SID,
        ex_date=EX,
        amount=1.0,
        verdict=verdict,
        retract_source_action_id=retract,
        ticker="X",
        evidence="test",
    )


def _close(
    conn: duckdb.DuckDBPyConnection,
    reviews: tuple[ReviewedGroup, ...] | None,
    sid: str = SID,
    *,
    spin_offs: bool = False,
) -> float:
    frame = adjusted_prices_as_of(
        conn,
        T,
        [SID, CLEAN],
        include_dividends=True,
        include_spin_offs=spin_offs,
        dividend_reviews=reviews,
    )
    row = frame.filter((pl.col("security_id") == sid) & (pl.col("session") == BEFORE))
    return float(row["close"].item())


def _dropped(
    conn: duckdb.DuckDBPyConnection, reviews: tuple[ReviewedGroup, ...] | None
) -> list[tuple[str, date, float, str]]:
    frame = dropped_dividends_as_of(conn, T, [SID, CLEAN], dividend_reviews=reviews)
    return [
        (r["security_id"], r["ex_date"], r["ratio_or_amount"], r["reason"])
        for r in frame.iter_rows(named=True)
    ]


def test_without_the_keyword_every_live_row_applies(store: duckdb.DuckDBPyConnection) -> None:
    """The ungated read is unchanged: an unexplained pair is summed (the #3015 hole)."""
    _dividend(store, "a")
    _dividend(store, "b")
    assert _close(store, None) == pytest.approx(100.0 * 0.99 * 0.99)
    assert _dropped(store, None) == []


def test_an_unexplained_pair_is_left_unapplied_and_reported(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _dividend(store, "a")
    _dividend(store, "b")
    assert _close(store, ()) == pytest.approx(100.0)
    assert _dropped(store, ()) == [
        (SID, EX, 1.0, UNEXPLAINED_DUPLICATE),
        (SID, EX, 1.0, UNEXPLAINED_DUPLICATE),
    ]


def test_a_pending_duplicate_applies_once(store: duckdb.DuckDBPyConnection) -> None:
    """A listed `duplicate` still holding both ids counts once, as reconcile counts it."""
    _dividend(store, "a")
    _dividend(store, "b")
    reviews = (_listed("duplicate", retract="b"),)
    assert _close(store, reviews) == pytest.approx(99.0)
    assert _dropped(store, reviews) == []


@pytest.mark.parametrize("verdict", ["distinct", "unresolved"])
def test_a_listed_distinct_or_unresolved_pair_applies_as_stored(
    store: duckdb.DuckDBPyConnection, verdict: Verdict
) -> None:
    _dividend(store, "a")
    _dividend(store, "b")
    reviews = (_listed(verdict),)
    assert _close(store, reviews) == pytest.approx(100.0 * 0.99 * 0.99)
    assert _dropped(store, reviews) == []


def test_a_repaired_duplicate_applies_once(store: duckdb.DuckDBPyConnection) -> None:
    _dividend(store, "a")
    reviews = (_listed("duplicate", retract="b"),)
    assert _close(store, reviews) == pytest.approx(99.0)
    assert _dropped(store, reviews) == []


def test_a_third_record_on_a_listed_duplicate_is_unapplied(
    store: duckdb.DuckDBPyConnection,
) -> None:
    for action_id in ("a", "b", "c"):
        _dividend(store, action_id)
    reviews = (_listed("duplicate", retract="b"),)
    assert _close(store, reviews) == pytest.approx(100.0)
    assert [r[3] for r in _dropped(store, reviews)] == [UNEXPLAINED_DUPLICATE] * 3


def test_the_gate_is_per_name(store: duckdb.DuckDBPyConnection) -> None:
    """Another name's unexplained pair in the same read leaves a clean name's dividend
    applied, so one bad group never refuses or skews the rest of the read."""
    _dividend(store, "a")
    _dividend(store, "b")
    _dividend(store, "c", sid=CLEAN)
    assert _close(store, (), sid=CLEAN) == pytest.approx(99.0)
    assert [r[0] for r in _dropped(store, ())] == [SID, SID]


def test_a_different_amount_on_the_same_day_is_not_a_group(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """Only exact equal-amount keys are classed (the reviewed rule), so a base plus a
    different-amount variable on one ex-date both apply."""
    _dividend(store, "a")
    _dividend(store, "b", amount=2.0)
    assert _close(store, ()) == pytest.approx(100.0 * 0.99 * 0.98)
    assert _dropped(store, ()) == []


def test_the_spin_off_read_is_gated_too(store: duckdb.DuckDBPyConnection) -> None:
    _dividend(store, "a")
    _dividend(store, "b")
    assert _close(store, (), spin_offs=True) == pytest.approx(100.0)
    pending = (_listed("duplicate", retract="b"),)
    assert _close(store, pending, spin_offs=True) == pytest.approx(99.0)


#: #3025: a predecessor whose live chain (#821) re-keys its rows to `SID`, known before
#: `T`, so `live_actions_as_of` and the gated SQL both read them under the successor.
PRED = "SEC_PRED"


def _chain(conn: duckdb.DuckDBPyConnection) -> None:
    insert_row(
        conn,
        "successor_chains",
        {
            "predecessor_id": PRED,
            "successor_id": SID,
            "evidence_accession": "0000000001-21-000001",
            "evidence_form": "8-K12B",
            "retracted": False,
            "withdrawn_known_at": None,
            "known_at": KNOWN,
            "ingested_at": KNOWN,
            "source": "edgar",
            "provenance": "filing",
        },
    )


def test_a_predecessors_unexplained_pair_is_gated_under_its_successor(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """#3025: the pair stored on the predecessor is classed under the chain-mapped id, so
    the successor's read leaves both unapplied and reports them under the successor."""
    _chain(store)
    _dividend(store, "a", sid=PRED)
    _dividend(store, "b", sid=PRED)
    assert _close(store, None) == pytest.approx(100.0 * 0.99 * 0.99)
    assert _close(store, ()) == pytest.approx(100.0)
    assert _dropped(store, ()) == [
        (SID, EX, 1.0, UNEXPLAINED_DUPLICATE),
        (SID, EX, 1.0, UNEXPLAINED_DUPLICATE),
    ]


def test_a_predecessors_pending_duplicate_listed_under_the_successor_applies_once(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _chain(store)
    _dividend(store, "a", sid=PRED)
    _dividend(store, "b", sid=PRED)
    reviews = (_listed("duplicate", retract="b"),)
    assert _close(store, reviews) == pytest.approx(99.0)
    assert _dropped(store, reviews) == []


def test_a_pair_split_across_the_chain_is_one_group(store: duckdb.DuckDBPyConnection) -> None:
    """One identity on the predecessor and one on the successor are one equal-amount
    group under the successor: unexplained, both unapplied; listed, applied once."""
    _chain(store)
    _dividend(store, "a", sid=PRED)
    _dividend(store, "b")
    assert _close(store, ()) == pytest.approx(100.0)
    assert [r[3] for r in _dropped(store, ())] == [UNEXPLAINED_DUPLICATE] * 2
    assert _close(store, (_listed("duplicate", retract="a"),)) == pytest.approx(99.0)


# --- a combined row beside its legs (#4098) ---------------------------------------------


def test_an_unexplained_combined_row_is_unapplied_and_its_legs_apply(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """RLI 2026-11-30's shape: legs 3.00 and 0.18 beside the combined 3.18. Ungated, all
    three apply (the #4098 overcount); gated, the payment applies once, as its legs, and
    the combined row is reported."""
    _dividend(store, "a", amount=3.0)
    _dividend(store, "b", amount=0.18)
    _dividend(store, "c", amount=3.18)
    legs = 100.0 * 0.97 * (1 - 0.18 / 100)
    assert _close(store, None) == pytest.approx(legs * (1 - 3.18 / 100))
    assert _close(store, ()) == pytest.approx(legs)
    assert _dropped(store, ()) == [(SID, EX, 3.18, UNEXPLAINED_DUPLICATE)]
    assert _close(store, (), spin_offs=True) == pytest.approx(legs)


def test_equal_legs_beside_their_combined_row_apply_once(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """FCX 2026-10-15's shape: a base and a variable of 0.075 each beside the combined
    0.15. The legs are explained by the combined row, so they apply and it does not."""
    _dividend(store, "a", amount=0.075)
    _dividend(store, "b", amount=0.075)
    _dividend(store, "c", amount=0.15)
    assert _close(store, ()) == pytest.approx(100.0 * (1 - 0.075 / 100) ** 2)
    assert _dropped(store, ()) == [(SID, EX, 0.15, UNEXPLAINED_DUPLICATE)]


def test_a_reviewed_combined_duplicate_applies_the_legs(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _dividend(store, "a", amount=3.0)
    _dividend(store, "b", amount=0.18)
    _dividend(store, "c", amount=3.18)
    reviews = (
        ReviewedGroup(SID, EX, 3.18, "duplicate", "c", "X", "the combined record of a and b"),
    )
    assert _close(store, reviews) == pytest.approx(100.0 * 0.97 * (1 - 0.18 / 100))
    assert _dropped(store, reviews) == []
    distinct = (ReviewedGroup(SID, EX, 3.18, "distinct", "", "X", "a third payment"),)
    assert _close(store, distinct) == pytest.approx(
        100.0 * 0.97 * (1 - 0.18 / 100) * (1 - 3.18 / 100)
    )


def test_a_record_in_two_groups_is_reported_once(store: duckdb.DuckDBPyConnection) -> None:
    """GIC 2026-11-16's shape: legs 1.00 and 0.28 beside two 1.28 rows, an equal pair
    that are also both combined rows. The legs apply; each 1.28 is unapplied once."""
    _dividend(store, "a", amount=1.0)
    _dividend(store, "b", amount=0.28)
    _dividend(store, "c", amount=1.28)
    _dividend(store, "d", amount=1.28)
    assert _close(store, ()) == pytest.approx(100.0 * 0.99 * (1 - 0.28 / 100))
    assert _dropped(store, ()) == [(SID, EX, 1.28, UNEXPLAINED_DUPLICATE)] * 2


def test_a_duplicate_leg_keeps_the_equal_amount_gate(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """FCX's shape with one leg stored twice (0.075 x3 beside the combined 0.15): the
    legs no longer sum to the combined row, so they are not exempt and the equal-amount
    triple stays unapplied with it; the read never applies more than the payment."""
    for action_id in ("a", "a2", "b"):
        _dividend(store, action_id, amount=0.075)
    _dividend(store, "c", amount=0.15)
    assert _close(store, ()) == pytest.approx(100.0)
    assert sorted(r[2] for r in _dropped(store, ())) == [0.075, 0.075, 0.075, 0.15]
