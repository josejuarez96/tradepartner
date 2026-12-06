"""#4103: a return lead rests on the Alpaca assets snapshot known at the run.

`store_resolver` at a run before the snapshot's `known_at` gives no lead
(the snapshot is not yet known), and from it on the old symbol leads back."""

from __future__ import annotations

from datetime import UTC, date, datetime
from typing import Any

from tradepartner.config import Settings
from tradepartner.repair import store_resolver
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.schema import init_schema

VRM = "0001580864"
CHANGED = date(2024, 12, 2)
SNAP = datetime(2026, 9, 1, 14, tzinfo=UTC)
COMMON = {"ingested_at": SNAP, "source": "edgar", "provenance": "filing"}


def _shares(as_of: date, value: float, known: datetime) -> dict[str, Any]:
    return {
        "security_id": VRM,
        "fact_name": "shares_outstanding",
        "as_of_date": as_of,
        "value": value,
        "known_at": known,
        **COMMON,
    }


def _build(settings: Settings, *, new_symbol_asset: bool = False) -> None:
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(
            conn,
            "listings",
            {
                "security_id": VRM,
                "ticker": "VRM",
                "exchange": "NASDAQ",
                "class_title": "Common Stock, $0.001 par value",
                "valid_from": date(2020, 8, 12),
                "known_at": datetime(2020, 8, 12, 21, tzinfo=UTC),
                **COMMON,
            },
        )
        insert_row(
            conn,
            "facts",
            _shares(date(2024, 10, 31), 1.786e6, datetime(2024, 11, 6, 21, tzinfo=UTC)),
        )
        insert_row(
            conn, "facts", _shares(date(2026, 7, 31), 5.48e6, datetime(2026, 8, 5, 21, tzinfo=UTC))
        )
        insert_row(
            conn,
            "symbol_changes",
            {
                "security_id": VRM,
                "old_symbol": "VRM",
                "new_symbol": "VRMMQ",
                "old_cusip": "92918V208",
                "new_cusip": "92918V208",
                "process_date": CHANGED,
                "source_action_id": "VRM-VRMMQ",
                "known_at": datetime(2024, 12, 3, 21, tzinfo=UTC),
                "ingested_at": SNAP,
                "source": "alpaca",
                "provenance": "action",
            },
        )
        assets = [("VRM", "NASDAQ")] + ([("VRMMQ", "OTC")] if new_symbol_asset else [])
        for symbol, exchange in assets:
            insert_row(
                conn,
                "borrow_status",
                {
                    "asset_id": f"asset-{symbol}",
                    "symbol": symbol,
                    "exchange": exchange,
                    "status": "active",
                    "tradable": True,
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


def test_a_snapshot_known_after_the_run_gives_no_lead(settings: Settings) -> None:
    _build(settings)
    with open_for_write(settings) as conn:
        before = store_resolver(conn, datetime(2026, 8, 20, 21, tzinfo=UTC), settings)
        after = store_resolver(conn, datetime(2026, 9, 10, 21, tzinfo=UTC), settings)
    assert before.lead("VRM", date(2026, 8, 19)) is None
    assert before.report.return_leads == 0
    assert after.lead("VRM", date(2026, 9, 9)) == VRM
    assert after.returned_from(VRM, "VRM") == CHANGED


def test_an_asset_still_trading_as_the_new_symbol_gives_no_lead(settings: Settings) -> None:
    _build(settings, new_symbol_asset=True)
    with open_for_write(settings) as conn:
        resolver = store_resolver(conn, datetime(2026, 9, 10, 21, tzinfo=UTC), settings)
    assert resolver.lead("VRM", date(2026, 9, 9)) is None
