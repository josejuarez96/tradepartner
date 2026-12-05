"""No look-ahead in the reviewed-list dividend gate (#3015).

The gate classes only the dividend rows known at `t`: a second identity of an
equal-amount payment known after `t` cannot leave the first unapplied at `t`. The gated
reads on the full store equal the same reads on the store truncated to `known_at <= t`
at every probe, and the direct assertion pins both sides of the second id's `known_at`.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime
from typing import Any

import duckdb
import numpy as np
import polars as pl
import pytest

from lookahead.harness import TruncatedStore, probe_timestamps
from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.explore.engine import _price_windows
from tradepartner.store import schema
from tradepartner.store.asof import (
    UNEXPLAINED_DUPLICATE,
    _adjustment_events_as_of,
    adjusted_prices_as_of,
    dropped_dividends_as_of,
)
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.dividend_reviews import DUPLICATE, ReviewedGroup

SID = "SEC_DUP_LATE"
SESSIONS = [date(2021, 1, d) for d in (4, 5, 6, 7, 8, 11, 12, 13, 14, 15)]
EX = date(2021, 1, 11)
FIRST_KNOWN = datetime(2021, 1, 8, 21, tzinfo=UTC)
#: The vendor's second record of the same payment arrives after the ex-date.
SECOND_KNOWN = datetime(2021, 1, 13, 21, tzinfo=UTC)


@pytest.fixture
def store() -> Iterator[duckdb.DuckDBPyConnection]:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    for session in SESSIONS:
        known_at = datetime(session.year, session.month, session.day, 21, tzinfo=UTC)
        insert_row(
            conn,
            "prices_daily",
            {
                "security_id": SID,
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
    for action_id, known_at in (("a", FIRST_KNOWN), ("b", SECOND_KNOWN)):
        insert_row(
            conn,
            "corporate_actions",
            {
                "security_id": SID,
                "action_type": "dividend",
                "ex_date": EX,
                "ratio_or_amount": 1.0,
                "source_action_id": action_id,
                "cancelled": False,
                "known_at": known_at,
                "ingested_at": known_at,
                "source": "test",
                "provenance": "action",
            },
        )
    try:
        yield conn
    finally:
        conn.close()


def test_gated_reads_invariant_under_truncation(store: duckdb.DuckDBPyConnection) -> None:
    truncated = TruncatedStore(store)
    try:
        for t in probe_timestamps(store):
            cut = truncated.at(t)
            full = adjusted_prices_as_of(store, t, include_dividends=True, dividend_reviews=())
            got = adjusted_prices_as_of(cut, t, include_dividends=True, dividend_reviews=())
            assert full.equals(got), f"adjusted disagreed at T={t!r}"
            full_dropped = dropped_dividends_as_of(store, t, dividend_reviews=())
            got_dropped = dropped_dividends_as_of(cut, t, dividend_reviews=())
            assert full_dropped.equals(got_dropped), f"dropped disagreed at T={t!r}"
    finally:
        truncated.close()


def test_a_second_record_known_later_gates_only_from_its_known_at(
    store: duckdb.DuckDBPyConnection,
) -> None:
    def close_before_ex(t: datetime) -> float:
        frame = adjusted_prices_as_of(store, t, include_dividends=True, dividend_reviews=())
        return float(frame.filter(pl.col("session") == date(2021, 1, 8))["close"].item())

    before = datetime(2021, 1, 12, 22, tzinfo=UTC)
    after = datetime(2021, 1, 14, 22, tzinfo=UTC)
    assert close_before_ex(before) == pytest.approx(99.0)
    assert dropped_dividends_as_of(store, before, dividend_reviews=()).is_empty()
    assert close_before_ex(after) == pytest.approx(100.0)
    reasons = dropped_dividends_as_of(store, after, dividend_reviews=())["reason"].to_list()
    assert reasons == [UNEXPLAINED_DUPLICATE, UNEXPLAINED_DUPLICATE]


def _event_windows(
    store: duckdb.DuckDBPyConnection,
    t: datetime,
    reviews: tuple[ReviewedGroup, ...] = (),
) -> np.ndarray[Any, Any]:
    """The explore engine's event-vintage close windows (lags 0..5) read at `t`."""
    panel = pl.DataFrame(
        {
            "security_id": [SID] * len(SESSIONS),
            "session": SESSIONS,
            "cl": [session_close(day) for day in SESSIONS],
        }
    ).with_row_index("rid")
    raw = panel.select("security_id", "session").with_columns(pl.lit(100.0).alias("close"))
    actions = _adjustment_events_as_of(store, t, Settings(_env_file=None), dividend_reviews=reviews)
    return _price_windows(panel, raw, actions).for_security(SID, 5)


def test_a_later_duplicate_does_not_change_an_earlier_event_flag(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """#3871: the explore gate is the one known at each event's close, not at the read
    limit. The events closed before the second record was known read the same windows
    at a later read limit as at a read limit before it arrived; later events are gated."""
    before = datetime(2021, 1, 12, 22, tzinfo=UTC)
    after = datetime(2021, 1, 15, 22, tzinfo=UTC)
    early, late = _event_windows(store, before), _event_windows(store, after)
    known_by = [i for i, day in enumerate(SESSIONS) if session_close(day) < SECOND_KNOWN]
    np.testing.assert_array_equal(late[:, known_by], early[:, known_by])
    # Jan 12's lag-2 close (Jan 8, before the ex-date) carries the single dividend.
    assert late[2, SESSIONS.index(date(2021, 1, 12))] == pytest.approx(99.0)
    # From Jan 13's close both records are known: the unexplained pair applies neither.
    assert late[2, SESSIONS.index(date(2021, 1, 13))] == pytest.approx(100.0)


def _jan8_seen_from(windows: np.ndarray[Any, Any]) -> dict[date, float]:
    """The Jan 8 close (the last before the ex-date) as each event from Jan 12 reads it."""
    base = SESSIONS.index(date(2021, 1, 8))
    return {day: float(windows[i - base, i]) for i, day in enumerate(SESSIONS) if i > base + 1}


def test_the_gate_lifts_when_the_duplicate_is_cancelled(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """A cancel of the second record re-applies the first from the cancel's known
    time on, and leaves the gated events in between gated."""
    cancel_known = datetime(2021, 1, 14, 22, tzinfo=UTC)
    insert_row(
        store,
        "corporate_actions",
        {
            "security_id": SID,
            "action_type": "dividend",
            "ex_date": EX,
            "ratio_or_amount": 1.0,
            "source_action_id": "b",
            "cancelled": True,
            "known_at": cancel_known,
            "ingested_at": cancel_known,
            "source": "test",
            "provenance": "action",
        },
    )
    late = _event_windows(store, datetime(2021, 1, 15, 22, tzinfo=UTC))
    assert _jan8_seen_from(late) == {
        date(2021, 1, 12): pytest.approx(99.0),
        date(2021, 1, 13): pytest.approx(100.0),
        date(2021, 1, 14): pytest.approx(100.0),
        date(2021, 1, 15): pytest.approx(99.0),
    }


def test_a_reviewed_duplicate_applies_once_at_every_event(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """A listed duplicate whose retract id arrives later is `repaired` before it and
    `pending` after: the payment applies once at every event either side."""
    reviews = (ReviewedGroup(SID, EX, 1.0, DUPLICATE, "b", "DUP", "test"),)
    late = _event_windows(store, datetime(2021, 1, 15, 22, tzinfo=UTC), reviews)
    assert list(_jan8_seen_from(late).values()) == pytest.approx([99.0] * 4)


# --- a combined row known after its legs (#4098) ----------------------------------------

COMBINED = "SEC_COMBINED_LATE"


@pytest.fixture
def combined_store() -> Iterator[duckdb.DuckDBPyConnection]:
    """Legs 3.00 and 0.18 known before the ex-date, the combined 3.18 after it."""
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    for session in SESSIONS:
        known_at = datetime(session.year, session.month, session.day, 21, tzinfo=UTC)
        insert_row(
            conn,
            "prices_daily",
            {
                "security_id": COMBINED,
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
    for action_id, amount, known_at in (
        ("a", 3.0, FIRST_KNOWN),
        ("b", 0.18, FIRST_KNOWN),
        ("c", 3.18, SECOND_KNOWN),
    ):
        insert_row(
            conn,
            "corporate_actions",
            {
                "security_id": COMBINED,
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
    try:
        yield conn
    finally:
        conn.close()


def test_combined_gate_invariant_under_truncation(
    combined_store: duckdb.DuckDBPyConnection,
) -> None:
    truncated = TruncatedStore(combined_store)
    try:
        for t in probe_timestamps(combined_store):
            cut = truncated.at(t)
            full = adjusted_prices_as_of(
                combined_store, t, include_dividends=True, dividend_reviews=()
            )
            got = adjusted_prices_as_of(cut, t, include_dividends=True, dividend_reviews=())
            assert full.equals(got), f"adjusted disagreed at T={t!r}"
            full_dropped = dropped_dividends_as_of(combined_store, t, dividend_reviews=())
            got_dropped = dropped_dividends_as_of(cut, t, dividend_reviews=())
            assert full_dropped.equals(got_dropped), f"dropped disagreed at T={t!r}"
    finally:
        truncated.close()


def test_a_combined_row_known_later_gates_only_from_its_known_at(
    combined_store: duckdb.DuckDBPyConnection,
) -> None:
    """Before the combined row is known the legs apply alone and nothing is dropped;
    after, the legs still apply and only the combined row is left unapplied. The
    event-vintage read (#3871) never unapplies a leg at any instant."""
    legs = 100.0 * 0.97 * (1 - 0.18 / 100)

    def close_before_ex(t: datetime) -> float:
        frame = adjusted_prices_as_of(
            combined_store, t, include_dividends=True, dividend_reviews=()
        )
        return float(frame.filter(pl.col("session") == date(2021, 1, 8))["close"].item())

    before = datetime(2021, 1, 12, 22, tzinfo=UTC)
    after = datetime(2021, 1, 14, 22, tzinfo=UTC)
    assert close_before_ex(before) == pytest.approx(legs)
    assert dropped_dividends_as_of(combined_store, before, dividend_reviews=()).is_empty()
    assert close_before_ex(after) == pytest.approx(legs)
    dropped = dropped_dividends_as_of(combined_store, after, dividend_reviews=())
    assert dropped.select("ratio_or_amount", "reason").rows() == [(3.18, UNEXPLAINED_DUPLICATE)]
    events = _adjustment_events_as_of(
        combined_store, after, Settings(_env_file=None), dividend_reviews=()
    ).filter(pl.col("action_type") == "dividend")
    by_id = {
        said: part.sort("known_at")["factor"].to_list()
        for (said,), part in events.partition_by("source_action_id", as_dict=True).items()
    }
    assert all(f is not None for f in by_id["a"] + by_id["b"])
    assert by_id["c"][-1] is None
