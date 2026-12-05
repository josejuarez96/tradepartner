"""A cover page naming no exchange keeps a listed name on the fetch (#4103).

Caris's `CAI` 10-Q of 2026-11-04 names no exchange, so its newest listing row
reads `NONE` and the bar fetch dropped a live Nasdaq name. A `NONE` (or blank)
row now passes universe rule 2 while the security has a live row on the list
and Alpaca's assets snapshot known at the read lists its symbol active and
tradable on an exchange of the list; without that snapshot, or with the asset
on OTC or inactive, it still fails, as a `NONE` row after a delisting must.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, date, datetime

import duckdb
import pytest

from tradepartner.adapters.alpaca_prices import ListingResolver
from tradepartner.backfill import _window_names
from tradepartner.config import Settings
from tradepartner.ingest import _price_names
from tradepartner.store.db import configure_connection, insert_row
from tradepartner.store.schema import init_schema
from tradepartner.universe import _current_listings, on_universe_exchange

NOW = datetime(2021, 6, 30, 21, tzinfo=UTC)
SESSION = date(2021, 6, 29)
RUN = datetime(2026, 10, 5, 12, 0, tzinfo=UTC)
COMMON = {"ingested_at": RUN, "source": "edgar", "provenance": "filing"}
FILED = datetime(2015, 3, 1, 21, tzinfo=UTC)
OLD = (date(2019, 1, 2), datetime(2019, 1, 2, 21, tzinfo=UTC))
NEW = (date(2020, 6, 1), datetime(2020, 6, 1, 21, tzinfo=UTC))
#: The assets snapshot: after the NONE rows, before NOW.
SNAP = datetime(2021, 3, 1, 14, tzinfo=UTC)

#: security -> its listing rows (exchange, valid_from, known_at).
CASES: dict[str, list[tuple[str, date, datetime]]] = {
    "LIVE": [("NASDAQ", *OLD), ("NONE", *NEW)],
    "BLANK": [("NYSE", *OLD), ("", *NEW)],
    "MOVED": [("NASDAQ", *OLD), ("NONE", *NEW)],  # Alpaca has it on OTC
    "HALTED": [("NASDAQ", *OLD), ("NONE", *NEW)],  # Alpaca has it inactive
    "UNSEEN": [("NASDAQ", *OLD), ("NONE", *NEW)],  # not in the snapshot
    "ONLYNONE": [("NONE", *OLD)],  # no row on the list ever
}
#: symbol -> (Alpaca exchange, status, tradable).
ASSETS = {
    "LIVE": ("NASDAQ", "active", True),
    "BLANK": ("NYSE", "active", True),
    "MOVED": ("OTC", "active", True),
    "HALTED": ("NASDAQ", "inactive", False),
    "ONLYNONE": ("NASDAQ", "active", True),
}
FETCHED = {"LIVE", "BLANK"}
REFUSED = {"MOVED", "HALTED", "UNSEEN", "ONLYNONE"}


def _build(conn: duckdb.DuckDBPyConnection, *, snapshot: bool) -> None:
    for sid, rows in CASES.items():
        insert_row(
            conn,
            "securities",
            {"security_id": sid, "cik": sid, "name": sid, "known_at": FILED, **COMMON},
        )
        insert_row(
            conn,
            "classifications",
            {
                "security_id": sid,
                "sic": 3570,
                "security_type": "common",
                "rule": "common_default",
                "known_at": FILED,
                **COMMON,
            },
        )
        for exchange, valid_from, known_at in rows:
            insert_row(
                conn,
                "listings",
                {
                    "security_id": sid,
                    "ticker": sid,
                    "exchange": exchange,
                    "class_title": "Common Stock",
                    "valid_from": valid_from,
                    "known_at": known_at,
                    **COMMON,
                },
            )
    if not snapshot:
        return
    for symbol, (exchange, status, tradable) in ASSETS.items():
        insert_row(
            conn,
            "borrow_status",
            {
                "asset_id": f"asset-{symbol}",
                "symbol": symbol,
                "exchange": exchange,
                "status": status,
                "tradable": tradable,
                "marginable": False,
                "shortable": False,
                "easy_to_borrow": False,
                "borrow_status": "",
                "fractionable": False,
                "present": True,
                "known_at": SNAP,
                "ingested_at": SNAP,
                "source": "alpaca",
                "provenance": "snapshot",
            },
        )


def _store(*, snapshot: bool) -> duckdb.DuckDBPyConnection:
    c = duckdb.connect(":memory:")
    configure_connection(c)
    init_schema(c)
    _build(c, snapshot=snapshot)
    return c


@pytest.fixture
def conn() -> Iterator[duckdb.DuckDBPyConnection]:
    c = _store(snapshot=True)
    yield c
    c.close()


def test_the_daily_fetch_keeps_a_listed_name_whose_newest_row_names_no_exchange(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    fetch, listed, *_ = _price_names(conn, NOW, SESSION, Settings(_env_file=None))
    assert fetch >= FETCHED
    assert listed >= FETCHED
    assert not REFUSED & fetch
    assert not REFUSED & listed


def test_a_backfill_window_fetches_such_a_name_too(conn: duckdb.DuckDBPyConnection) -> None:
    window = (date(2021, 6, 1), date(2021, 6, 29))
    ids, listed, *_ = _window_names(
        conn, NOW, window, Settings(_env_file=None), ListingResolver([])
    )
    assert set(ids) >= FETCHED
    assert set(listed) >= FETCHED
    assert not REFUSED & set(ids)


def test_without_an_assets_snapshot_a_none_row_still_drops_the_name() -> None:
    c = _store(snapshot=False)
    try:
        fetch, *_ = _price_names(c, NOW, SESSION, Settings(_env_file=None))
        assert not (FETCHED | REFUSED) & fetch
    finally:
        c.close()


def test_a_snapshot_known_after_t_moves_nothing(conn: duckdb.DuckDBPyConnection) -> None:
    """No look-ahead: at a read before the snapshot's `known_at` the NONE rows
    drop their names, as on a store without it; from the snapshot on they pass."""
    settings = Settings(_env_file=None)
    before = datetime(2021, 2, 26, 21, tzinfo=UTC)
    fetch, *_ = _price_names(conn, before, date(2021, 2, 26), settings)
    assert not FETCHED & fetch
    window = (date(2021, 2, 1), date(2021, 2, 26))
    ids, *_ = _window_names(conn, before, window, settings, ListingResolver([]))
    assert not FETCHED & set(ids)
    assert _price_names(conn, NOW, SESSION, settings)[0] >= FETCHED


def test_rule_2_needs_both_a_live_list_row_and_the_alpaca_listing() -> None:
    exchanges = ["NASDAQ", "NYSE", "NYSE_AMERICAN"]
    row = {"exchange": "NONE"}
    assert not on_universe_exchange(row, exchanges)
    assert not on_universe_exchange({**row, "on_listed_exchange": True}, exchanges)
    assert not on_universe_exchange({**row, "alpaca_listed": True}, exchanges)
    assert on_universe_exchange(
        {**row, "on_listed_exchange": True, "alpaca_listed": True}, exchanges
    )
    # OTC stays off the list whatever Alpaca says.
    assert not on_universe_exchange(
        {"exchange": "OTC", "on_listed_exchange": True, "alpaca_listed": True}, exchanges
    )


def test_universe_membership_reads_the_snapshot_known_at_t(
    conn: duckdb.DuckDBPyConnection,
) -> None:
    """No look-ahead in rule 2's membership rows: before the snapshot's
    `known_at` no row carries `alpaca_listed`, so a NONE row stays off."""
    settings = Settings(_env_file=None)
    before = _current_listings(
        conn, datetime(2021, 2, 26, 21, tzinfo=UTC), date(2021, 2, 26), settings
    )
    after = _current_listings(conn, NOW, SESSION, settings)
    exchanges = settings.universe.exchanges
    assert not any(on_universe_exchange(before[sid], exchanges) for sid in FETCHED)
    assert all(on_universe_exchange(after[sid], exchanges) for sid in FETCHED)
    assert not any(on_universe_exchange(after[sid], exchanges) for sid in REFUSED)
