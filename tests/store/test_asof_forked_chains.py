"""A store-wide as-of read never resolves a forked predecessor (#3368).

A predecessor with more than one live successor chain at `t` is read under its
own id (no re-key to any successor) and the read logs a counted warning; a
scoped read still refuses (`refuse_forked_chains`, #3356), and so does a scoped
spin-off read whose child is forked. A second chain known only after `t` is no
fork at `t`.
"""

from __future__ import annotations

import logging
from datetime import UTC, date, datetime, timedelta

import duckdb
import polars as pl
import pytest

from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.store import asof
from tradepartner.store.asof import (
    ForkedChainError,
    adjusted_prices_as_of,
    live_actions_as_of,
    prices_as_of,
    refuse_forked_chains,
    unvalued_spin_offs_as_of,
)
from tradepartner.store.db import insert_row

PRED, SUCC, SUCC2 = "0001000010", "0001000011", "0001000099"
CHAIN_AT = datetime(2020, 2, 7, 20, 30, tzinfo=UTC)
FORK_AT = datetime(2020, 6, 1, 20, 30, tzinfo=UTC)
LOGGER = "tradepartner.store.asof"


@pytest.fixture(autouse=True)
def _fresh_warning_memo() -> None:
    """The warning logs once per `(t, fork set)` per process (#4026)."""
    asof._WARNED_FORKS.clear()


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


def _fork(conn: duckdb.DuckDBPyConnection) -> None:
    insert_row(conn, "successor_chains", _chain(PRED, SUCC2, FORK_AT))


def _ids(frame: pl.DataFrame) -> set[str]:
    return set(frame["security_id"].unique().to_list())


def test_a_store_wide_read_keeps_a_forked_predecessor_under_its_own_id(
    chain_fixture_store: duckdb.DuckDBPyConnection, caplog: pytest.LogCaptureFixture
) -> None:
    _fork(chain_fixture_store)
    at = FORK_AT + timedelta(hours=1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        prices = prices_as_of(chain_fixture_store, at)
        actions = live_actions_as_of(chain_fixture_store, at)
    assert PRED in _ids(prices) and SUCC2 not in _ids(prices)
    own = prices.filter(pl.col("security_id") == PRED)
    assert own["session"].min() == date(2019, 1, 8)
    # The successor keeps only its own bars; none of the predecessor's.
    assert prices.filter(pl.col("security_id") == SUCC)["session"].min() >= date(2020, 2, 4)
    assert PRED in set(actions["security_id"].to_list())
    warned = [r.getMessage() for r in caplog.records if r.name == LOGGER]
    assert warned and all(m.startswith("1 forked predecessor(s)") and PRED in m for m in warned)


def test_a_scoped_read_still_refuses_the_fork(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    _fork(chain_fixture_store)
    at = FORK_AT + timedelta(hours=1)
    for name in (PRED, SUCC, SUCC2):
        with pytest.raises(ForkedChainError, match=PRED):
            refuse_forked_chains(chain_fixture_store, at, [name])


def test_a_second_chain_known_after_t_is_no_fork_at_t(
    chain_fixture_store: duckdb.DuckDBPyConnection, caplog: pytest.LogCaptureFixture
) -> None:
    _fork(chain_fixture_store)
    at = FORK_AT - timedelta(hours=1)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        prices = prices_as_of(chain_fixture_store, at)
    assert PRED not in _ids(prices)
    assert prices.filter(pl.col("security_id") == SUCC)["session"].min() == date(2019, 1, 8)
    assert not [r for r in caplog.records if r.name == LOGGER]
    refuse_forked_chains(chain_fixture_store, at, [PRED, SUCC])


# --- a forked spin-off child -----------------------------------------------------------

P, C, S1, S2 = "PAR", "CHD", "CS1", "CS2"
SESSIONS = [date(2024, 1, d) for d in (2, 3, 4, 5, 8, 9)]
EX = SESSIONS[3]


def _bar(security_id: str, session: date, close: float) -> dict[str, object]:
    stamp = session_close(session)
    return {
        "security_id": security_id,
        "session": session,
        "open": close,
        "high": close,
        "low": close,
        "close": close,
        "volume": 1000,
        "known_at": stamp,
        "ingested_at": stamp,
        "source": "alpaca",
        "provenance": "bar",
    }


@pytest.fixture
def spin_store() -> duckdb.DuckDBPyConnection:
    from tradepartner.store.db import configure_connection
    from tradepartner.store.schema import init_schema

    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    init_schema(conn)
    for session in SESSIONS:
        insert_row(conn, "prices_daily", _bar(P, session, 100.0))
    for session in SESSIONS[3:]:
        insert_row(conn, "prices_daily", _bar(C, session, 20.0))
    stamp = session_close(EX)
    insert_row(
        conn,
        "corporate_actions",
        {
            "security_id": C,
            "action_type": "spinoff",
            "ex_date": EX,
            "ratio_or_amount": 0.5,
            "announced_at": None,
            "source_action_id": P,
            "cancelled": False,
            "known_at": stamp,
            "ingested_at": stamp,
            "source": "alpaca",
            "provenance": "action",
        },
    )
    known = session_close(SESSIONS[4])
    insert_row(conn, "successor_chains", _chain(C, S1, known))
    insert_row(conn, "successor_chains", _chain(C, S2, known))
    return conn


def test_a_scoped_spin_off_read_refuses_a_forked_child(
    spin_store: duckdb.DuckDBPyConnection,
) -> None:
    at = session_close(SESSIONS[5])
    settings = Settings(_env_file=None)
    with pytest.raises(ForkedChainError, match=C):
        adjusted_prices_as_of(
            spin_store, at, [P], include_dividends=True, include_spin_offs=True, settings=settings
        )
    with pytest.raises(ForkedChainError, match=C):
        unvalued_spin_offs_as_of(spin_store, at, [P], settings=settings)


def test_a_store_wide_spin_off_read_values_a_forked_child_under_its_own_id(
    spin_store: duckdb.DuckDBPyConnection, caplog: pytest.LogCaptureFixture
) -> None:
    at = session_close(SESSIONS[5])
    settings = Settings(_env_file=None)
    with caplog.at_level(logging.WARNING, logger=LOGGER):
        frame = adjusted_prices_as_of(
            spin_store, at, None, include_dividends=True, include_spin_offs=True, settings=settings
        )
        unvalued = unvalued_spin_offs_as_of(spin_store, at, None, settings=settings)
    assert _ids(frame) == {P, C}
    assert unvalued.is_empty()
    close = frame.filter((pl.col("security_id") == P) & (pl.col("session") == SESSIONS[0]))
    assert close["close"].item() == pytest.approx(100.0 * 0.9, abs=1e-12)
    assert any("1 forked predecessor(s)" in r.getMessage() for r in caplog.records)


def test_a_spin_off_child_forked_only_after_t_is_no_fork_at_t(
    spin_store: duckdb.DuckDBPyConnection,
) -> None:
    at = session_close(SESSIONS[3])  # both chains are known later, at SESSIONS[4]
    frame = adjusted_prices_as_of(
        spin_store,
        at,
        [P],
        include_dividends=True,
        include_spin_offs=True,
        settings=Settings(_env_file=None),
    )
    assert _ids(frame) == {P}
