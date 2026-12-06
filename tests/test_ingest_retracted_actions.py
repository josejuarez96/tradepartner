"""The actions ingest does not bring back a retracted key (#4215): `repair-4099` moved a
combined dividend out and the next nightly inserted the same Alpaca id again."""

from __future__ import annotations

from dataclasses import replace
from datetime import date, timedelta
from typing import Any

import duckdb
import pytest

from tradepartner import ingest
from tradepartner.adapters.prices import ActionType, CorporateAction
from tradepartner.calendar import session_close
from tradepartner.config import Settings
from tradepartner.store.db import insert_row, open_for_write
from tradepartner.store.retracted_rows import restore, retract, unrestored_action_keys
from tradepartner.store.schema import init_schema

SID, AID = "SEC_D", "ca-div-1"
EX = date(2026, 12, 4)
KNOWN = session_close(date(2026, 12, 3))
INGESTED = KNOWN + timedelta(hours=2)
LATER = INGESTED + timedelta(days=2)
RETRACT_AT = INGESTED + timedelta(days=1)
WINDOW = (date(2026, 12, 1), date(2026, 12, 7))


def _row(aid: str, amount: float) -> dict[str, Any]:
    return {
        "security_id": SID,
        "action_type": "dividend",
        "ex_date": EX,
        "ratio_or_amount": amount,
        "announced_at": None,
        "source_action_id": aid,
        "cancelled": False,
        "known_at": KNOWN,
        "ingested_at": INGESTED,
        "source": "alpaca",
        "provenance": "action",
    }


def _vendor(aid: str = AID, amount: float = 0.29) -> CorporateAction:
    return CorporateAction(
        security_id=SID,
        action_type=ActionType.DIVIDEND,
        ex_date=EX,
        ratio_or_amount=amount,
        known_at=KNOWN,
        source="alpaca",
        source_action_id=aid,
    )


@pytest.fixture
def store(settings: Settings) -> Settings:
    with open_for_write(settings) as conn:
        init_schema(conn)
        insert_row(conn, "corporate_actions", _row(AID, 0.29))
        insert_row(conn, "corporate_actions", _row("ca-div-2", 0.16))
    return settings


def _ids(settings: Settings) -> list[str]:
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        return [
            str(r[0])
            for r in conn.execute(
                "SELECT source_action_id FROM corporate_actions ORDER BY 1"
            ).fetchall()
        ]


def _retract(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        retract(
            conn,
            "corporate_actions",
            [(SID, AID, "", None)],
            "combined row",
            "repair-test",
            "rule",
            at=RETRACT_AT,
        )


def test_a_retracted_key_the_vendor_still_serves_stays_out(store: Settings) -> None:
    _retract(store)
    assert _ids(store) == ["ca-div-2"]

    stats: dict[str, int] = {}
    with open_for_write(store) as conn:
        added = ingest._add_actions(
            conn, [_vendor(), _vendor("ca-div-2", 0.16)], WINDOW, ingested_at=LATER, stats=stats
        )

    assert added == 0
    assert stats == {"actions_retracted_skipped": 1}
    assert _ids(store) == ["ca-div-2"]


def test_a_changed_revision_of_a_retracted_key_stays_out(store: Settings) -> None:
    _retract(store)
    with open_for_write(store) as conn:
        ingest._add_actions(conn, [_vendor(amount=0.30)], WINDOW, ingested_at=LATER)
    assert _ids(store) == ["ca-div-2"]


def test_after_a_restore_the_key_is_no_longer_skipped(store: Settings) -> None:
    _retract(store)
    with open_for_write(store) as conn:
        restore(conn, table="corporate_actions", key=(SID, AID, "", None), at=LATER)
        assert unrestored_action_keys(conn, [SID]) == frozenset()
        stats: dict[str, int] = {}
        added = ingest._add_actions(
            conn, [_vendor()], WINDOW, ingested_at=LATER + timedelta(days=1), stats=stats
        )
    assert added == 0  # the restored row equals the vendor's: a normal no-op, not a skip
    assert "actions_retracted_skipped" not in stats
    assert _ids(store) == ["ca-div-1", "ca-div-2"]


def test_the_key_is_per_security(store: Settings) -> None:
    _retract(store)
    other = _vendor()
    other = replace(other, security_id="SEC_OTHER")
    with open_for_write(store) as conn:
        added = ingest._add_actions(conn, [other], WINDOW, ingested_at=LATER)
    assert added == 1
