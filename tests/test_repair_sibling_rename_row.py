"""#4120: a rename row on the bare id never takes its sibling class's ticker.

Solid Power (CIK 1844862), as the real store holds it on 2026-12-05: the
bare id lists the SPAC's `DCRC` from 2021-06-04, Alpaca's `DCRC -> SLDP` of
2021-12-09 sits on the bare id, and the common's class id lists `SLDP` from
its first cover page of 2022-03-23. The 12-05 EDGAR leg wrote the change as a
`snapshot` listing row on the bare id (`derive_rename_listings`, #3057), `SLDP`
from 2021-12-09, open-ended and known 2026-12-05 05:32 ET. The later-class
rule then gave every `SLDP` session to the bare id, and the 06:07 ingest wrote
the 2026-11-27 to 12-04 bars a second time, on the bare id.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from typing import Any

import pytest

from tradepartner.adapters.alpaca_prices import ListingResolver, _drop_sibling_renames
from tradepartner.adapters.prices import bar_known_at
from tradepartner.calendar import is_session
from tradepartner.config import Settings
from tradepartner.repair import RepairRefused, repair_resolution, store_resolver
from tradepartner.store import registry
from tradepartner.store.db import insert_row, open_for_write, open_read_only
from tradepartner.store.schema import init_schema

BASE = "0001844862"
CLASS = "0001844862:common-stock"
SPY = "0000884394"
SPAC_LISTED = date(2021, 6, 4)
CHANGED = date(2021, 12, 9)
CLASS_LISTED = date(2022, 3, 23)
#: The 12-05 EDGAR leg's companies-snapshot fetch, the rename row's `known_at`.
RENAME_KNOWN = datetime(2026, 12, 5, 10, 32, 38, tzinfo=UTC)
#: The 06:07 ET ingest that wrote the duplicates.
DUPLICATED = datetime(2026, 12, 5, 11, 7, 20, tzinfo=UTC)
DUPLICATE_SESSIONS = (date(2026, 11, 27), date(2026, 12, 4))
RUN = datetime(2026, 12, 5, 18, tzinfo=UTC)
#: An unrelated id whose stored bar no listing gives it: a store-wide repair
#: finds it, a run scoped to the bare ids never touches it.
OTHER = "0000777777"
REL = "repair-4120-test"


def _at(day: date, hour: int = 0) -> datetime:
    return datetime.combine(day, time(hour), tzinfo=UTC)


def _sessions(first: date, last: date) -> list[date]:
    days = (first + timedelta(days=n) for n in range((last - first).days + 1))
    return [day for day in days if is_session(day)]


def _row(
    sid: str,
    ticker: str,
    valid_from: date,
    known_at: datetime,
    provenance: str = "filing",
    title: str | None = "Common stock",
) -> dict[str, Any]:
    return {
        "security_id": sid,
        "ticker": ticker,
        "exchange": "NYSE ARCA" if ticker == "SPY" else "NASDAQ",
        "class_title": title,
        "valid_from": valid_from,
        "retracted": False,
        "known_at": known_at,
        "ingested_at": max(known_at, datetime(2026, 10, 3, tzinfo=UTC)),
        "source": "edgar",
        "provenance": provenance,
    }


SPAC_ROW = _row(BASE, "DCRC", SPAC_LISTED, _at(SPAC_LISTED, 20), title="Class A common stock")
#: `derive_rename_listings`' row: no class title, the snapshot's provenance.
RENAME_ROW = _row(BASE, "SLDP", CHANGED, RENAME_KNOWN, provenance="snapshot", title=None)
CLASS_ROW = _row(CLASS, "SLDP", CLASS_LISTED, _at(CLASS_LISTED, 12))
CHANGE: Mapping[str, Any] = {
    "security_id": BASE,
    "old_symbol": "DCRC",
    "new_symbol": "SLDP",
    "process_date": CHANGED,
}


def _bar(conn: Any, sid: str, day: date, close: float, ingested: datetime | None = None) -> None:
    known = bar_known_at(day)
    insert_row(
        conn,
        "prices_daily",
        {
            "security_id": sid,
            "session": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1000,
            "known_at": known if ingested is None else max(known, ingested),
            "ingested_at": known + timedelta(hours=1) if ingested is None else ingested,
            "source": "alpaca_sip",
            "provenance": "bar",
        },
    )


@pytest.fixture
def store(tmp_path: Path) -> Settings:
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "store.duckdb"), "lock_retry_seconds": 1},
        ingest={"max_missing_share": 1.0},
    )
    with open_for_write(settings) as conn:
        init_schema(conn)
        for sid, known in [
            (BASE, _at(date(2021, 2, 12), 22)),
            (CLASS, _at(CLASS_LISTED, 12)),
            (SPY, _at(date(2021, 1, 4), 21)),
        ]:
            insert_row(
                conn,
                "securities",
                {
                    "security_id": sid,
                    "cik": sid[:10],
                    "name": sid,
                    "benchmark": sid == SPY,
                    "known_at": known,
                    "ingested_at": max(known, datetime(2026, 10, 3, tzinfo=UTC)),
                    "source": "edgar",
                    "provenance": "filing",
                },
            )
        for row in (
            _row(SPY, "SPY", date(1993, 1, 29), _at(date(2021, 1, 4), 21)),
            SPAC_ROW,
            RENAME_ROW,
            CLASS_ROW,
        ):
            insert_row(conn, "listings", row)
        insert_row(
            conn,
            "symbol_changes",
            {
                **CHANGE,
                "old_cusip": "83422N105",
                "new_cusip": "83422N105",
                "source_action_id": "8a73105d",
                "known_at": _at(date(2021, 12, 10), 21),
                "ingested_at": datetime(2026, 10, 16, 8, 50, tzinfo=UTC),
                "source": "alpaca",
                "provenance": "action",
            },
        )
        for day in _sessions(date(2021, 11, 1), DUPLICATE_SESSIONS[1]):
            _bar(conn, SPY, day, 500.0)
        for day in _sessions(date(2021, 11, 1), CHANGED - timedelta(days=1)):
            _bar(conn, BASE, day, 10.0)  # the SPAC as DCRC
        for day in _sessions(CHANGED, CLASS_LISTED - timedelta(days=1)):
            _bar(conn, BASE, day, 12.0)  # Solid Power as SLDP before its class id's row
        for day in _sessions(CLASS_LISTED, DUPLICATE_SESSIONS[1]):
            _bar(conn, CLASS, day, 1.5)  # the common's own series
        for day in _sessions(*DUPLICATE_SESSIONS):
            _bar(conn, BASE, day, 1.5, ingested=DUPLICATED)  # the 06:07 duplicates
    return settings


def test_the_class_id_keeps_its_ticker_after_the_rename_row_is_known(store: Settings) -> None:
    with open_read_only(store) as conn:
        resolver = store_resolver(conn, RUN, store)
    assert resolver.resolve("SLDP", date(2026, 12, 4)) == CLASS
    assert resolver.resolve("SLDP", CLASS_LISTED) == CLASS
    assert not resolver.holds(BASE, date(2026, 12, 1))
    assert resolver.holds(CLASS, date(2026, 12, 1))
    # The bare id still trades as SLDP from the change to the class id's row.
    assert resolver.resolve("SLDP", CHANGED) == BASE
    assert resolver.resolve("SLDP", date(2022, 3, 22)) == BASE
    assert resolver.resolve("DCRC", date(2021, 12, 8)) == BASE
    assert resolver.report.sibling_renames_dropped == 1


def test_the_repair_finds_only_the_bare_ids_duplicates(store: Settings) -> None:
    result = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    duplicates = {(BASE, day) for day in _sessions(*DUPLICATE_SESSIONS)}
    assert set(result.found.bars) == duplicates
    assert not result.orphans
    assert set(result.duplicates) == duplicates
    assert not [key for key in result.found.bars if key[0] == CLASS]


def test_the_mapping_is_the_one_before_the_rename_row_was_known(store: Settings) -> None:
    """No look-ahead, and no change to what a run before the row saw: the
    resolver at 12-04 (rename row not yet known) maps every session as the
    fixed resolver at 12-05 does."""
    with open_read_only(store) as conn:
        before = store_resolver(conn, RENAME_KNOWN - timedelta(hours=12), store)
        after = store_resolver(conn, RUN, store)
    for day in _sessions(CHANGED - timedelta(days=5), date(2022, 4, 30)):
        assert before.resolve("SLDP", day) == after.resolve("SLDP", day)
        assert before.resolve("DCRC", day) == after.resolve("DCRC", day)
    assert before.report.sibling_renames_dropped == 0


def test_a_sibling_row_not_yet_known_drops_nothing() -> None:
    """No look-ahead: the sibling's row must be among the listings known at
    the run. Before its cover page is known, the rename row stands and the
    bare id holds the ticker."""
    resolver = ListingResolver([SPAC_ROW, RENAME_ROW], symbol_changes=[CHANGE])
    assert resolver.resolve("SLDP", date(2022, 6, 1)) == BASE
    assert resolver.report.sibling_renames_dropped == 0


def test_only_a_snapshot_rename_row_before_the_siblings_row_is_dropped() -> None:
    changes = [(BASE, CHANGED, "DCRC", "SLDP")]
    kept, dropped = _drop_sibling_renames([SPAC_ROW, RENAME_ROW, CLASS_ROW], changes, None)
    assert dropped == 1 and RENAME_ROW not in kept and CLASS_ROW in kept
    # A cover page naming the ticker on the bare id is evidence of its own.
    filing = {**RENAME_ROW, "provenance": "filing"}
    assert _drop_sibling_renames([SPAC_ROW, filing, CLASS_ROW], changes, None)[1] == 0
    # No stored change into the ticker: the row is not a restated change.
    assert _drop_sibling_renames([SPAC_ROW, RENAME_ROW, CLASS_ROW], [], None)[1] == 0
    # A row starting on another day restates no change of this one.
    moved = {**RENAME_ROW, "valid_from": date(2022, 1, 3)}
    assert _drop_sibling_renames([SPAC_ROW, moved, CLASS_ROW], changes, None)[1] == 0
    # A sibling listing the ticker first: the later-class rule already
    # leaves the rename row's span out, nothing to drop.
    early = {**CLASS_ROW, "valid_from": date(2021, 12, 1)}
    assert _drop_sibling_renames([SPAC_ROW, RENAME_ROW, early], changes, None)[1] == 0
    # Another company's later row of the ticker is no sibling.
    other = {**CLASS_ROW, "security_id": "0000999999"}
    assert _drop_sibling_renames([SPAC_ROW, RENAME_ROW, other], changes, None)[1] == 0


def _add_other_and_release(settings: Settings) -> None:
    with open_for_write(settings) as conn:
        _bar(conn, OTHER, date(2026, 12, 1), 3.0)
        registry.open_data_release(conn, conn, name=REL, backup_path="b.duckdb", reason="#4120")


def _bar_keys(settings: Settings) -> set[tuple[str, date]]:
    with open_read_only(settings) as conn:
        rows = conn.execute("SELECT security_id, session FROM prices_daily").fetchall()
    return {(str(sid), day) for sid, day in rows}


def test_a_scoped_repair_retracts_only_the_duplicates(store: Settings) -> None:
    _add_other_and_release(store)
    everywhere = repair_resolution(store, clock=lambda: RUN, dry_run=True)
    assert (OTHER, date(2026, 12, 1)) in everywhere.found.bars
    before = _bar_keys(store)
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True, securities=[BASE])
    duplicates = {(BASE, day) for day in _sessions(*DUPLICATE_SESSIONS)}
    assert set(dry.found.bars) == duplicates == set(dry.duplicates)
    done = repair_resolution(
        store,
        clock=lambda: RUN,
        expect=(dry.bar_rows, dry.action_rows),
        release=REL,
        securities=[BASE],
    )
    assert set(done.found.bars) == duplicates
    assert _bar_keys(store) == before - duplicates
    with open_read_only(store) as conn:
        kept = conn.execute(
            "SELECT count(*) FROM retracted_rows WHERE table_name = 'prices_daily'"
        ).fetchone()
        message = conn.execute(
            "SELECT message FROM ingestion_runs WHERE mode = 'repair'"
        ).fetchone()
    assert kept is not None and kept[0] == len(duplicates)  # ADR 0029: evidence kept
    assert message is not None and "scoped to 1 securities" in str(message[0])


def test_a_scoped_repair_refuses_a_key_that_is_no_duplicate(store: Settings) -> None:
    _add_other_and_release(store)
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True, securities=[BASE, OTHER])
    before = _bar_keys(store)
    with pytest.raises(RepairRefused, match="only duplicates"):
        repair_resolution(
            store,
            clock=lambda: RUN,
            expect=(dry.bar_rows, dry.action_rows),
            release=REL,
            allow_orphans=dry.orphan_keys,
            securities=[BASE, OTHER],
        )
    assert _bar_keys(store) == before


def test_a_scoped_repair_refuses_an_action_it_would_retract(store: Settings) -> None:
    """A scoped run retracts duplicate bars only: an action on a listed id
    the resolver no longer gives it is left for an unscoped run."""
    _add_other_and_release(store)
    with open_for_write(store) as conn:
        insert_row(
            conn,
            "corporate_actions",
            {
                "security_id": BASE,
                "action_type": "dividend",
                "ex_date": date(2026, 12, 2),
                "ratio_or_amount": 0.25,
                "announced_at": None,
                "source_action_id": "div-4120",
                "cancelled": False,
                "known_at": bar_known_at(date(2026, 12, 1)),
                "ingested_at": DUPLICATED,
                "source": "alpaca",
                "provenance": "action",
            },
        )
    dry = repair_resolution(store, clock=lambda: RUN, dry_run=True, securities=[BASE])
    assert dry.action_rows == 1
    before = _bar_keys(store)
    with pytest.raises(RepairRefused, match="action rows"):
        repair_resolution(
            store,
            clock=lambda: RUN,
            expect=(dry.bar_rows, dry.action_rows),
            release=REL,
            securities=[BASE],
        )
    assert _bar_keys(store) == before


def test_the_cli_scopes_a_dry_run_to_the_securities_file(store: Settings, tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    _add_other_and_release(store)
    app = cli.make_app(settings=lambda: store, clock=lambda: RUN)
    listed = tmp_path / "ids.txt"
    listed.write_text(f"{BASE}\n\n", encoding="utf-8")
    result = CliRunner().invoke(
        app, ["repair-resolution", "--dry-run", "--securities-file", str(listed)]
    )
    assert result.exit_code == 0, result.output
    assert f"would retract {len(_sessions(*DUPLICATE_SESSIONS))} bar rows" in result.output
    assert OTHER not in result.output
    empty = tmp_path / "empty.txt"
    empty.write_text("\n", encoding="utf-8")
    refused = CliRunner().invoke(
        app, ["repair-resolution", "--dry-run", "--securities-file", str(empty)]
    )
    assert refused.exit_code != 0
    assert "lists no security id" in refused.output
