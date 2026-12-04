"""Execution and sell-condition journal rules."""

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest
from test_picks import _store_with_bars, listing

from tradepartner.adapters.broker import Fill, OrderRequest, Side
from tradepartner.config import Settings
from tradepartner.discovery import note, note_cmd
from tradepartner.picks import guard, journal, journal_cmd, journal_exec, reconcile, record
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.rules import PicksConfig, parse_pick_file


def test_condition_checks_only_an_available_session_close() -> None:
    session = date(2026, 12, 7)
    future = date(2026, 12, 8)
    condition = journal_exec.parse_condition(
        "facts: x | sell: close below 33.00, or after 3 sessions | hold_days: 3"
    )
    assert (
        journal_exec.condition_state(condition, session, date(2026, 12, 4), None, None) == "unknown"
    )
    assert (
        journal_exec.condition_state(condition, session, date(2026, 12, 4), 34.0, future)
        == "unknown"
    )
    assert (
        journal_exec.condition_state(condition, session, date(2026, 12, 4), 34.0, session)
        == "not_met"
    )
    assert (
        journal_exec.condition_state(condition, session, date(2026, 12, 4), 32.0, session) == "met"
    )
    assert (
        journal_exec.condition_state(
            condition, date(2026, 12, 10), session, 34.0, date(2026, 12, 10)
        )
        == "met"
    )


def test_uncheckable_sell_text_is_never_guessed() -> None:
    assert journal_exec.parse_condition("sell: when momentum fades").checked is False
    assert journal_exec.parse_condition("sell: close below 33 or on bad news").checked is False


def test_exit_attribution_needs_a_recorded_reason() -> None:
    assert journal_exec.exit_kind([], "met") == "unknown"
    assert journal_exec.exit_kind(["aged_out"], "met") == "aged_out"
    assert journal_exec.exit_kind(["guard_hard_loss"], "met") == "guard"
    assert journal_exec.exit_kind(["stated_condition"], "met") == "stated_condition"


def test_shortfall_splits_and_missing_prices() -> None:
    at = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    row = journal_exec.shortfall(10.0, 11.0, 12.0, 13.0, 100.0, 40.0, "buy", at, at)
    assert row is not None
    assert row["overnight_delay"] == 100.0
    assert row["execution"] == 40.0
    assert row["missed_exposure"] == 120.0
    assert (
        journal_exec.shortfall(float("nan"), 11.0, 12.0, 13.0, 100.0, 40.0, "buy", at, at) is None
    )


def test_fully_filled_notional_order_has_no_missed_exposure() -> None:
    at = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    row = journal_exec.shortfall(10, 10, 11, 12, 10, 100 / 11, "buy", at, at, 100)
    assert row is not None
    assert row["intended_notional"] == 100
    assert row["filled_notional"] == pytest.approx(100)
    assert row["missed_exposure"] == pytest.approx(0)
    assert row["intended_quantity_basis"] == "notional_at_open"


def test_nightly_writes_keyed_order_and_condition_rows(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"], days=35)
    directory = picks_dir(settings, PicksConfig().select("slow"))
    decision_at = datetime(2026, 12, 4, 22, tzinfo=UTC)
    picks = parse_pick_file(listing('AAA,0.05,"facts: x | sell: close below 49"'))
    record.store_list(directory, picks, decision_at, 99)
    sent_at = datetime(2026, 12, 7, 14, tzinfo=UTC)
    reconcile.note_sent(
        directory, "slow", OrderRequest("order-a", "AAA", Side.BUY, quantity=10), sent_at
    )
    filled_at = datetime(2026, 12, 7, 15, tzinfo=UTC)
    reconcile.note_fills(
        directory,
        "slow",
        reconcile.sent_orders(directory, "slow"),
        [Fill("order-a", "AAA", Side.BUY, 4, 51, filled_at, "fill-a")],
        datetime(2026, 12, 8, 22, tzinfo=UTC),
    )
    guard.append(directory, "slow", "equity", sent_at, equity=10_000.0)
    at = datetime(2026, 12, 8, 22, tzinfo=UTC)
    journal_cmd.snapshot_step(settings, lambda: at, "slow")
    journal_cmd.snapshot_step(settings, lambda: at, "slow")
    rows = journal.rows(directory)
    shortfalls = [r for r in rows if r["row"] == journal_exec.SHORTFALL]
    conditions = [r for r in rows if r["row"] == journal_exec.CONDITION]
    assert len(shortfalls) == len(conditions) == 1
    assert shortfalls[0]["filled_quantity"] == 4
    assert shortfalls[0]["intended_quantity"] == 10
    assert shortfalls[0]["execution"] == 4
    assert shortfalls[0]["account"] == "paper"
    assert conditions[0]["state"] == "not_met"
    assert conditions[0]["account"] == "paper"

    # Exit on the ninth; the tenth's lower close cannot fire the condition at exit.
    sell_at = datetime(2026, 12, 9, 14, tzinfo=UTC)
    reconcile.note_sent(
        directory, "slow", OrderRequest("order-b", "AAA", Side.SELL, quantity=4), sell_at
    )
    reconcile.note_fills(
        directory,
        "slow",
        reconcile.sent_orders(directory, "slow"),
        [Fill("order-b", "AAA", Side.SELL, 4, 50, sell_at, "fill-b")],
        datetime(2026, 12, 10, 22, tzinfo=UTC),
    )
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE prices_daily SET close = 1 WHERE session = '2026-12-10'")
        # A late revision to the exit-day close was not known on the exit day.
        revised_at = datetime(2026, 12, 10, 21, tzinfo=UTC)
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
            "volume, known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', '2026-12-09', 50, 51, 1, 1, 1000000, ?, ?, 'x', 'bar')",
            [revised_at, revised_at],
        )
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 10, 22, tzinfo=UTC), "slow")
    exits = [r for r in journal.rows(directory) if r["row"] == journal_exec.EXIT]
    assert len(exits) == 1
    assert exits[0]["session"] == "2026-12-09"
    assert exits[0]["condition_state"] == "not_met"
    assert exits[0]["exit_kind"] == "unknown"


def test_weekly_note_summarizes_recorded_execution(tmp_path: Path) -> None:
    now = datetime(2026, 12, 9, 22, tzinfo=UTC)
    for key, row in enumerate(
        (
            {
                "row": journal_exec.SHORTFALL,
                "overnight_delay": 10,
                "execution": 4,
                "missed_exposure": 2,
            },
            {
                "row": journal_exec.SHORTFALL,
                "overnight_delay": 20,
                "execution": 6,
                "missed_exposure": None,
            },
            {"row": journal_exec.EXIT, "exit_kind": "aged_out"},
        )
    ):
        journal.append_row(tmp_path, {"book": "slow", "known_at": now.isoformat(), **row}, str(key))
    view = note_cmd.read_execution(tmp_path, "slow", now)
    assert view is not None
    assert (view.overnight, view.execution, view.missed, view.mechanical) == (15, 5, 2, 1)
    rendered = note.render(note.NoteData(now, now.date(), execution=(view,)), note.NoteConfig())
    assert "median per-order shortfall to date (n=2)" in rendered
    assert "stated condition 0, mechanical 1, unknown 0" in rendered


def test_nightly_skips_nonfinite_decision_price_and_notes_it(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"], days=35)
    directory = picks_dir(settings, PicksConfig().select("slow"))
    record.store_list(
        directory,
        parse_pick_file(listing("AAA,0.05,x")),
        datetime(2026, 12, 4, 22, tzinfo=UTC),
        99,
    )
    at = datetime(2026, 12, 7, 14, tzinfo=UTC)
    reconcile.note_sent(
        directory, "slow", OrderRequest("order-nan", "AAA", Side.BUY, quantity=10), at
    )
    guard.append(directory, "slow", "equity", at, equity=10_000.0)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE prices_daily SET close = 'NaN'::DOUBLE WHERE session = '2026-12-04'")
    line = journal_cmd.snapshot_step(
        settings, lambda: datetime(2026, 12, 8, 22, tzinfo=UTC), "slow"
    )
    assert "skipped 1" in line
    assert not [r for r in journal.rows(directory) if r["row"] == journal_exec.SHORTFALL]
