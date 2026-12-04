"""Implementation shortfall, sell-condition checks and exit classes in the journal (#3887)."""

from __future__ import annotations

import ast
import inspect
import math
import re
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from test_picks import _store_with_bars, listing

from tradepartner.adapters.broker import Fill, Order, OrderRequest, OrderStatus, Side
from tradepartner.config import Settings
from tradepartner.discovery import note, note_cmd
from tradepartner.picks import (
    guard,
    journal,
    journal_cmd,
    journal_exec,
    journal_exec_cmd,
    reconcile,
    record,
)
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.journal_risk import JournalConfig
from tradepartner.picks.rules import PicksConfig, parse_pick_file

BOOK = "slow"
LIST_AT = datetime(2026, 12, 4, 22, tzinfo=UTC)  # Friday list, after that day's bars
SENT_AT = datetime(2026, 12, 7, 14, tzinfo=UTC)  # Monday 09:00 New York, before the open
FILL_AT = datetime(2026, 12, 7, 15, tzinfo=UTC)


def _dir(s: Settings) -> Path:
    return picks_dir(s, PicksConfig().select(BOOK))


def _bar(s: Settings, day: str, known: datetime, close: float, open_: float = 50.0) -> None:
    """A revision of AAA's bar for `day`, known at `known`."""
    with duckdb.connect(s.store.path) as conn:
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, volume, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', ?, ?, 60, 1, ?, 1000000, ?, ?, 'x', 'bar')",
            [day, open_, close, known, known],
        )


def _book(s: Settings, reason: str = '"facts: x | sell: close below 49"') -> Path:
    """A stored Friday list naming AAA, a Monday buy of 10 shares, 4 filled at 51."""
    _store_with_bars(s, ["AAA"], days=35)
    d = _dir(s)
    record.store_list(d, parse_pick_file(listing(f"AAA,0.05,{reason}")), LIST_AT, 99)
    reconcile.note_sent(d, BOOK, OrderRequest("order-a", "AAA", Side.BUY, quantity=10), SENT_AT)
    reconcile.note_fills(
        d,
        BOOK,
        reconcile.sent_orders(d, BOOK),
        [Fill("order-a", "AAA", Side.BUY, 4, 51, FILL_AT, "fill-a")],
        datetime(2026, 12, 8, 13, tzinfo=UTC),
    )
    guard.append(d, BOOK, "equity", SENT_AT, equity=10_000.0)
    return d


def _rows(d: Path, kind: str) -> list[dict[str, object]]:
    return [r for r in journal.rows(d) if r["row"] == kind]


# ---- pure: parsing, states, the split, exit classes -------------------------------------


@pytest.mark.parametrize(
    ("text", "below", "above", "sessions"),
    [
        ("close below 33", 33.0, None, None),
        ("Close below $33.50, or close above 60", 33.5, 60.0, None),
        ("close below 33 or after 20 sessions", 33.0, None, 20),
        ("after 5 trading sessions.", None, None, 5),
    ],
)
def test_checkable_conditions_parse(
    text: str, below: float | None, above: float | None, sessions: int | None
) -> None:
    c = journal_exec.parse_condition(text)
    assert (c.checked, c.below, c.above, c.sessions) == (True, below, above, sessions)


@pytest.mark.parametrize(
    "text",
    [
        "",
        "when momentum fades",
        "close below 33 or on bad news",
        "close below 33 and after 5 sessions",
        "close below 0",
        "after 0 sessions",
        "close below 30 or close below 20",
        "gross margin below 20%",
    ],
)
def test_anything_else_is_unchecked_never_guessed(text: str) -> None:
    c = journal_exec.parse_condition(text)
    assert c.checked is False
    assert journal_exec.condition_state(c, date(2026, 12, 7), date(2026, 12, 9), 1.0) == (
        "unchecked"
    )


#: the desk's real NTSK pick (data/picks/fast/archive/desk-fast-2026-12-03-*/final.csv), cut down
_NTSK_REASON = (
    "facts: 8-K 0001193125-26-485197 (filed 2026-12-02, accepted 21:10Z after the close) "
    "Item 2.02 results | sell: close below 33.00, or at hold_days | hold_days: 3 | "
    "event: Q3 FY27 results after close 2026-12-02"
)


def test_real_desk_sell_condition_is_checked() -> None:
    text = journal_exec.sell_text(_NTSK_REASON)
    assert text == "close below 33.00, or at hold_days"
    assert journal_exec.hold_days(_NTSK_REASON) == 3
    c = journal_exec.parse_condition(text, journal_exec.hold_days(_NTSK_REASON))
    assert (c.checked, c.below, c.above, c.sessions) == (True, 33.0, None, 3)
    entry = date(2026, 12, 3)
    assert journal_exec.condition_state(c, entry, date(2026, 12, 4), 32.5) == "met"
    assert journal_exec.condition_state(c, entry, date(2026, 12, 4), 36.0) == "not_met"
    # N completed sessions after entry, as in `after 3 sessions`: 12-04 (1), 12-07 (2), 12-08 (3)
    assert journal_exec.condition_state(c, entry, date(2026, 12, 7), 36.0) == "not_met"
    assert journal_exec.condition_state(c, entry, date(2026, 12, 8), 36.0) == "met"
    assert journal_exec.stated_time_exit_met(c, entry, date(2026, 12, 7)) is False
    assert journal_exec.stated_time_exit_met(c, entry, date(2026, 12, 8)) is True


@pytest.mark.parametrize(
    "text",
    [
        "close below 33 or at hold_days or on bad news",
        "close below 33 at hold_days",
    ],
)
def test_hold_days_clause_with_junk_stays_unchecked(text: str) -> None:
    assert journal_exec.parse_condition(text, 3).checked is False


@pytest.mark.parametrize("hold", [None, 0, -2])
def test_hold_days_clause_without_a_valid_hold_days_is_unchecked(hold: int | None) -> None:
    assert journal_exec.parse_condition("close below 33.00, or at hold_days", hold).checked is False


@pytest.mark.parametrize(
    ("reason", "want"),
    [
        ("a | hold_days: 5 | b", 5),
        ("a | hold_days: x", None),
        ("a | hold_days: 0", None),
        ("a", None),
    ],
)
def test_hold_days_reads_the_picks_own_segment(reason: str, want: int | None) -> None:
    assert journal_exec.hold_days(reason) == want


def test_sell_text_is_the_sell_segment_and_hold_days_is_not_part_of_it() -> None:
    assert journal_exec.sell_text(_NTSK_REASON) == "close below 33.00, or at hold_days"
    assert journal_exec.sell_text("facts: x | hold_days: 5") == ""


def test_condition_state_needs_that_sessions_close() -> None:
    c = journal_exec.parse_condition("close below 33 or after 3 sessions")
    entry, day = date(2026, 12, 4), date(2026, 12, 7)  # 1 session held
    assert journal_exec.condition_state(c, entry, day, None) == "unknown"
    assert journal_exec.condition_state(c, entry, day, math.nan) == "unknown"
    assert journal_exec.condition_state(c, entry, day, 34.0) == "not_met"
    assert journal_exec.condition_state(c, entry, day, 32.0) == "met"
    # three sessions after the entry: met by time, even with no close
    assert journal_exec.condition_state(c, entry, date(2026, 12, 9), None) == "met"


def test_shortfall_parts_sum_to_paper_minus_actual() -> None:
    at = datetime(2026, 12, 7, 15, tzinfo=UTC)
    decision, opening, fill, close, want, got = 10.0, 11.0, 12.0, 13.0, 100.0, 40.0
    row = journal_exec.shortfall(
        decision=decision, opening=opening, fill=fill, deadline_close=close,
        intended_quantity=want, filled_quantity=got, side="buy", submit_at=at, fill_at=at,
    )  # fmt: skip
    assert row is not None
    assert (row["overnight_delay"], row["execution"], row["missed_exposure"]) == (100, 40, 120)
    paper = want * (close - decision)
    actual = got * (close - fill)
    total = row["overnight_delay"] + row["execution"] + row["missed_exposure"]  # type: ignore[operator]
    assert total == pytest.approx(paper - actual)
    assert row["overnight_delay_bps"] == pytest.approx(100 / 1000 * 1e4)
    sell = journal_exec.shortfall(
        decision=decision, opening=opening, fill=fill, deadline_close=close,
        intended_quantity=want, filled_quantity=got, side="sell", submit_at=at, fill_at=at,
    )  # fmt: skip
    assert sell is not None and sell["overnight_delay"] == -100  # a rise helps a sale


def test_notional_buy_fully_filled_misses_nothing() -> None:
    at = datetime(2026, 12, 7, 15, tzinfo=UTC)
    row = journal_exec.shortfall(
        decision=10, opening=10, fill=11, deadline_close=12, intended_quantity=10,
        filled_quantity=100 / 11, side="buy", submit_at=at, fill_at=at, requested_notional=100,
    )  # fmt: skip
    assert row is not None
    assert row["missed_exposure"] == pytest.approx(0)
    assert row["intended_quantity_basis"] == "requested notional / open"


@pytest.mark.parametrize(
    "change",
    [
        {"decision": math.nan},
        {"opening": 0.0},
        {"fill": math.inf},
        {"deadline_close": -1.0},
        {"filled_quantity": 11.0},  # overfilled
        {"filled_quantity": -1.0},
        {"side": "hold"},
        {"fill_at": None},
    ],
)
def test_bad_shortfall_input_is_none(change: dict[str, object]) -> None:
    at = datetime(2026, 12, 7, 15, tzinfo=UTC)
    args: dict[str, object] = {
        "decision": 10.0, "opening": 10.0, "fill": 10.0, "deadline_close": 10.0,
        "intended_quantity": 10.0, "filled_quantity": 5.0, "side": "buy", "submit_at": at,
        "fill_at": at,
    }  # fmt: skip
    assert journal_exec.shortfall(**{**args, **change}) is None  # type: ignore[arg-type]


def test_exit_classes() -> None:
    k = journal_exec.exit_kind
    assert k([], "met") == "unknown"  # a met condition alone never names the cause
    assert k(["dropped_from_list"], "met") == "stated_condition"
    assert k(["dropped_from_list"], "not_met") == "dropped_from_list"
    assert k(["dropped_from_list"], "unchecked") == "dropped_from_list"
    assert k(["aged_out"], "met") == "aged_out"
    assert k(["side_flip"], "met") == "side_flip"
    assert k(["guard_liq_capped", "dropped_from_list"], "met") == "guard"
    assert k(["liquidation", "aged_out"], "met") == "liquidation"


def test_order_session_before_and_after_the_open_and_after_the_close() -> None:
    assert journal_exec_cmd.order_session(SENT_AT) == (date(2026, 12, 7), False)
    intraday = datetime(2026, 12, 7, 16, tzinfo=UTC)
    assert journal_exec_cmd.order_session(intraday) == (date(2026, 12, 7), True)
    evening = datetime(2026, 12, 7, 23, tzinfo=UTC)
    assert journal_exec_cmd.order_session(evening) == (date(2026, 12, 8), False)
    saturday = datetime(2026, 12, 5, 15, tzinfo=UTC)
    assert journal_exec_cmd.order_session(saturday) == (date(2026, 12, 7), False)


# ---- the nightly edge -------------------------------------------------------------------


def test_nightly_writes_one_shortfall_and_check_reruns_add_nothing(settings: Settings) -> None:
    d = _book(settings)
    _bar(settings, "2026-12-08", datetime(2026, 12, 8, 21, 31, tzinfo=UTC), close=52.0)
    # Tuesday night: the deadline (Tuesday) closed, but its fills may not be recorded yet
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 8, 22, tzinfo=UTC), BOOK)
    assert _rows(d, journal_exec.SHORTFALL) == []
    at = datetime(2026, 12, 9, 22, tzinfo=UTC)
    line = journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    assert "execution rows" in line
    journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["status"] == "measured"
    assert (row["decision_price"], row["open_price"], row["fill_price"]) == (50, 50, 51)
    assert (row["intended_quantity"], row["filled_quantity"]) == (10, 4)
    assert (row["overnight_delay"], row["execution"], row["missed_exposure"]) == (0, 4, 12)
    assert row["execution_bps"] == 80 and row["missed_exposure_bps"] == 240
    assert row["account"] == "paper" and "not modelled" in str(row["basis"])
    assert row["decision_relation"] == "the list for this session"
    checks = _rows(d, journal_exec.CONDITION)
    assert [(c["session"], c["state"]) for c in checks] == [
        ("2026-12-08", "not_met"),
        ("2026-12-09", "not_met"),
    ]
    assert checks[-1]["condition"] == "close below 49" and checks[-1]["account"] == "paper"


def test_records_only_nothing_but_journal_rows_change(settings: Settings) -> None:
    d = _book(settings)
    before = {p.name: p.read_bytes() for p in d.iterdir() if p.name != journal.JOURNAL}
    store = Path(settings.store.path).read_bytes()
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    after = {p.name: p.read_bytes() for p in d.iterdir() if p.name != journal.JOURNAL}
    after = {k: v for k, v in after.items() if not k.endswith(".lock")}
    before = {k: v for k, v in before.items() if not k.endswith(".lock")}
    assert after == before  # sent orders, fills, lists, guard: untouched
    assert Path(settings.store.path).read_bytes() == store  # the store is opened read-only
    assert _rows(d, journal_exec.SHORTFALL)


def test_the_edge_never_reaches_a_broker_or_the_order_path() -> None:
    tree = ast.parse(inspect.getsource(journal_exec_cmd))
    imported = {n.module for n in ast.walk(tree) if isinstance(n, ast.ImportFrom) and n.module} | {
        a.name for n in ast.walk(tree) if isinstance(n, ast.Import) for a in n.names
    }
    assert not any(
        m.startswith(("tradepartner.adapters", "tradepartner.execution")) for m in imported
    )
    source = inspect.getsource(journal_exec_cmd)
    for call in ("submit", "note_sent", "note_fills", "plan_orders", "store_list"):
        assert f"{call}(" not in source


def test_sent_record_keeps_size_and_old_rows_still_read(tmp_path: Path) -> None:
    reconcile.note_sent(tmp_path, BOOK, OrderRequest("b", "AAA", Side.BUY, notional=250.0), SENT_AT)
    path = tmp_path / reconcile.SENT
    path.write_text(
        path.read_text()
        + '{"book": "slow", "client_order_id": "old", "symbol": "BBB", "side": "sell", '
        '"at": "2026-12-01T14:00:00+00:00"}\n'
        '{"book": "slow", "client_order_id": "bad", "symbol": "CCC", "side": "buy", '
        '"at": "2026-12-01T14:00:00+00:00", "quantity": "junk", "notional": "NaN"}\n'
    )
    got = {x.client_order_id: x for x in reconcile.sent_orders(tmp_path, BOOK)}
    assert (got["b"].quantity, got["b"].notional) == (None, 250.0)
    assert (got["old"].quantity, got["old"].notional) == (None, None)
    assert (got["bad"].quantity, got["bad"].notional) == (None, None)  # never refuses a run


def test_decision_close_and_check_use_only_bars_known_then(settings: Settings) -> None:
    d = _book(settings)
    # revisions published later: Friday's close (after the list) and Wednesday's close
    # (after Wednesday ended in New York)
    _bar(settings, "2026-12-04", datetime(2026, 12, 5, 15, tzinfo=UTC), close=40.0)
    _bar(settings, "2026-12-09", datetime(2026, 12, 10, 14, tzinfo=UTC), close=40.0)
    at = datetime(2026, 12, 10, 15, tzinfo=UTC)  # Thursday 10:00: last completed is Wednesday
    journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["decision_price"] == 50  # not the 40 published after the list
    (check,) = _rows(d, journal_exec.CONDITION)
    assert check["session"] == "2026-12-09"
    assert (check["state"], check["close"]) == ("not_met", 50)  # the 40 came after the day


def test_bad_input_waits_then_is_recorded_unmeasured(settings: Settings) -> None:
    d = _book(settings)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE prices_daily SET close = 'NaN'::DOUBLE WHERE session = '2026-12-04'")
        conn.execute("UPDATE prices_daily SET close = 'NaN'::DOUBLE WHERE session = '2026-12-09'")
    line = journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    assert "waiting 1 (order-a: no usable 2026-12-04 close" in line
    assert _rows(d, journal_exec.SHORTFALL) == []
    (check,) = _rows(d, journal_exec.CONDITION)
    assert check["state"] == "unknown" and "no usable close" in str(check["note"])
    _, skipped = journal_exec_cmd.write_execution_rows(
        settings, BOOK, datetime(2026, 12, 10, 22, tzinfo=UTC), JournalConfig(exec_retry_sessions=1)
    )
    assert skipped == []
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["status"] == "unmeasured" and "2026-12-04 close" in str(row["reason"])


def _drop_sent_size(d: Path) -> None:
    path = d / reconcile.SENT
    path.write_text(re.sub(r'"quantity": [0-9.]+', '"quantity": null', path.read_text()))


def _broker_order(quantity: float) -> Order:
    return Order(
        "order-a", "AAA", Side.BUY, None, quantity, OrderStatus.FILLED, SENT_AT,
        filled_quantity=4, filled_avg_price=51.0, filled_at=FILL_AT,
    )  # fmt: skip


def test_an_order_with_no_recorded_size_waits_then_is_unmeasured(settings: Settings) -> None:
    d = _book(settings)
    _drop_sent_size(d)
    first = journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    assert "waiting 1 (order-a: requested size not recorded at send" in first
    assert _rows(d, journal_exec.SHORTFALL) == []
    late = datetime(2026, 12, 9, 22, tzinfo=UTC) + timedelta(days=14)
    journal_cmd.snapshot_step(settings, lambda: late, BOOK)
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["status"] == "unmeasured" and "size not recorded" in str(row["reason"])


def test_size_from_the_brokers_order_record_measures_an_old_row(settings: Settings) -> None:
    """The 12-03 shape: a sent row from before sizes were logged, then reconcile stores the
    broker's own record of what was submitted."""
    d = _book(settings)
    _drop_sent_size(d)
    (old,) = reconcile.sent_orders(d, BOOK)
    assert (old.quantity, old.notional) == (None, None)
    at = datetime(2026, 12, 8, 15, tzinfo=UTC)
    assert reconcile.note_sizes(d, BOOK, [old], {"order-a": _broker_order(quantity=10)}, at) == 1
    assert reconcile.note_sizes(d, BOOK, [old], {"order-a": _broker_order(quantity=10)}, at) == 0
    (got,) = reconcile.sent_orders(d, BOOK)
    assert (got.quantity, got.notional) == (10, None)
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["status"] == "measured" and row["intended_quantity"] == 10


def test_broker_size_never_overrides_a_logged_size_or_guesses(tmp_path: Path) -> None:
    reconcile.note_sent(
        tmp_path, BOOK, OrderRequest("order-a", "AAA", Side.BUY, quantity=10), SENT_AT
    )
    reconcile.note_sent(tmp_path, BOOK, OrderRequest("b", "AAA", Side.BUY, quantity=1), SENT_AT)
    path = tmp_path / reconcile.SENT
    path.write_text(path.read_text().replace('"quantity": 1.0', '"quantity": null', 1))
    sent = reconcile.sent_orders(tmp_path, BOOK)
    orders: dict[str, Order | None] = {
        "order-a": _broker_order(quantity=99),  # already sized at send: kept as logged
        "b": None,  # the broker has no record of it: nothing is invented
    }
    assert reconcile.note_sizes(tmp_path, BOOK, sent, orders, SENT_AT) == 0
    assert not (tmp_path / reconcile.SIZES).exists()
    got = {x.client_order_id: x for x in reconcile.sent_orders(tmp_path, BOOK)}
    assert (got["order-a"].quantity, got["b"].quantity) == (10, None)


def test_a_damaged_sizes_file_is_skipped_never_raised(tmp_path: Path) -> None:
    reconcile.note_sent(
        tmp_path, BOOK, OrderRequest("order-a", "AAA", Side.BUY, quantity=10), SENT_AT
    )
    (tmp_path / reconcile.SENT).write_text(
        (tmp_path / reconcile.SENT).read_text().replace('"quantity": 10.0', '"quantity": null')
    )
    (tmp_path / reconcile.SIZES).write_text(
        'not json\n{"book": "slow", "client_order_id": "order-a", "quantity": "NaN", '
        '"known_at": "2026-12-08T15:00:00+00:00"}\n'
        '{"book": "slow", "client_order_id": null, "notional": 9.0, '
        '"known_at": "2026-12-08T15:00:00+00:00"}\n'
        '{"book": "slow", "client_order_id": "order-a", "notional": 250.0}\n'
        '{"book": "slow", "client_order_id": "order-a", "notional": 7.0, '
        '"known_at": "2026-12-02T15:00:00"}\n'
        '{"book": "slow", "client_order_id": "order-a", "notional": 250.0, '
        '"known_at": "2026-12-08T15:00:00+00:00"}\n'
    )
    (got,) = reconcile.sent_orders(tmp_path, BOOK)
    assert (got.quantity, got.notional) == (None, 250.0)
    now = datetime(2026, 12, 9, tzinfo=UTC)
    assert reconcile.sent_orders(tmp_path, BOOK, now)[0].notional == 250.0  # naive known_at skipped
    (tmp_path / reconcile.SIZES).write_bytes(b"\xff\xfe not utf-8\n")
    (got,) = reconcile.sent_orders(tmp_path, BOOK)  # an unreadable file: unsized, no raise
    assert (got.quantity, got.notional) == (None, None)
    reconcile.note_sizes(tmp_path, BOOK, [got], {"order-a": _broker_order(10)}, SENT_AT)  # no raise


def test_a_size_known_after_the_journal_time_is_not_used(settings: Settings) -> None:
    d = _book(settings)
    _drop_sent_size(d)
    (old,) = reconcile.sent_orders(d, BOOK)
    reconcile.note_sizes(
        d, BOOK, [old], {"order-a": _broker_order(10)}, datetime(2026, 12, 12, 15, tzinfo=UTC)
    )
    at = datetime(2026, 12, 9, 22, tzinfo=UTC)  # a rerun as of before the size was stored
    assert reconcile.sent_orders(d, BOOK, at)[0].quantity is None
    assert reconcile.sent_orders(d, BOOK)[0].quantity == 10
    line = journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    assert "waiting 1" in line and _rows(d, journal_exec.SHORTFALL) == []


def test_a_broken_store_is_a_line_never_a_stopped_nightly(settings: Settings) -> None:
    _book(settings)
    Path(settings.store.path).write_bytes(b"not a database")
    line = journal_exec_cmd.execution_line(settings, BOOK, datetime(2026, 12, 9, 22, tzinfo=UTC))
    assert line.startswith("execution rows not recorded (")


def test_execution_rows_that_could_not_be_recorded_fail_the_nightly_step(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3940 (C4): a store lock error while writing the execution rows is a FAILED journal
    step, never an ok line that hides it."""
    import duckdb

    _book(settings)

    def locked(*a: object, **k: object) -> tuple[int, list[str]]:
        raise duckdb.IOException('IO Error: Could not set lock on file "store.duckdb"')

    monkeypatch.setattr(journal_exec_cmd, "write_execution_rows", locked)
    at = datetime(2026, 12, 9, 22, tzinfo=UTC)
    with pytest.raises(RuntimeError, match="execution rows not recorded \\(IOException"):
        journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    # the snapshot was written before the step failed: a rerun finds it
    assert "already written" in journal_cmd.write_snapshot(settings, BOOK, at)[1]


@pytest.mark.parametrize(
    ("revised_known", "kind"),
    [
        (datetime(2026, 12, 8, 21, 31, tzinfo=UTC), "stated_condition"),  # known by the list
        (datetime(2026, 12, 9, 1, tzinfo=UTC), "dropped_from_list"),  # published after it
    ],
)
def test_exit_is_judged_at_the_decision_close(
    settings: Settings, revised_known: datetime, kind: str
) -> None:
    d = _book(settings)
    # Tuesday: the book holds AAA; Tuesday's close is 48 (under 49) as known at `revised_known`
    _bar(settings, "2026-12-08", revised_known, close=48.0)
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 8, 21, 45, tzinfo=UTC), BOOK)
    tuesday_list = datetime(2026, 12, 8, 22, 30, tzinfo=UTC)
    text = (
        "list_date: 2026-12-08\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n"
        'BBB,0.05,"facts: y | sell: after 20 sessions"\n'
    )
    record.store_list(d, parse_pick_file(text), tuesday_list, 99, weekly=False)
    journal.note_plan(
        d, BOOK, tuesday_list, list_date=date(2026, 12, 8), session=date(2026, 12, 9),
        picks=[("BBB", 0.05)], cuts=[], closes=[("AAA", "sell")], aged=[],
    )  # fmt: skip
    sell_at = datetime(2026, 12, 9, 14, 31, tzinfo=UTC)
    reconcile.note_sent(d, BOOK, OrderRequest("order-b", "AAA", Side.SELL, quantity=4), sell_at)
    reconcile.note_fills(
        d,
        BOOK,
        reconcile.sent_orders(d, BOOK),
        [Fill("order-b", "AAA", Side.SELL, 4, 47, sell_at, "fill-b")],
        datetime(2026, 12, 9, 20, tzinfo=UTC),
    )
    at = datetime(2026, 12, 9, 22, tzinfo=UTC)
    journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    journal_cmd.snapshot_step(settings, lambda: at, BOOK)
    (row,) = _rows(d, journal_exec.EXIT)
    assert row["session"] == "2026-12-09" and row["decision_session"] == "2026-12-08"
    assert row["intervention_codes"] == ["dropped_from_list"]
    assert row["condition"] == "close below 49"
    assert row["exit_kind"] == kind
    assert row["condition_state"] == ("met" if kind == "stated_condition" else "not_met")


# ---- the weekly note --------------------------------------------------------------------


def test_note_reports_median_bps_and_exit_classes_behind_the_floor() -> None:
    now = datetime(2026, 12, 11, 22, tzinfo=UTC)
    rows: list[dict[str, object]] = [
        {"row": journal_exec.SHORTFALL, "status": "measured", "account": "paper",
         "decision_relation": "the list for this session", "overnight_delay_bps": float(i),
         "execution_bps": 2.0, "missed_exposure_bps": None,
         "known_at": now.isoformat()}
        for i in range(5)
    ]  # fmt: skip
    rows += [
        {"row": journal_exec.SHORTFALL, "status": "unmeasured", "known_at": now.isoformat()},
        {"row": journal_exec.EXIT, "exit_kind": "aged_out", "known_at": now.isoformat()},
        {"row": journal_exec.EXIT, "exit_kind": "stated_condition", "known_at": now.isoformat()},
    ]
    cfg = note.NoteConfig()
    view = note_cmd.read_management(rows, BOOK, now, cfg)
    assert (view.shortfalls, view.unmeasured) == (5, 1)
    assert view.shortfall_bps == (2.0, 2.0, None)
    assert view.exits == (("aged_out", 1), ("stated_condition", 1))
    low = note.render(note.NoteData(now, now.date(), management=(view,)), cfg)
    assert "Implementation shortfall to date: held back (n=5, 1 unmeasured or left out" in low
    assert "Exits to date by class: aged_out 1, stated_condition 1." in low
    shown = note.render(
        note.NoteData(now, now.date(), management=(view,)), note.NoteConfig(min_group_n=5)
    )
    assert "overnight delay +2.0 bp, execution +2.0 bp, missed exposure n/a" in shown
    assert "Paper fills: no impact, queue or price improvement modelled." in shown


def test_a_session_is_judged_by_the_condition_written_before_its_close(
    settings: Settings,
) -> None:
    """The list dated Tuesday is drawn from Tuesday's close: its moved stop applies from
    Wednesday, so Tuesday's close of 48 is a hit of the Friday stop at 49."""
    d = _book(settings)
    _bar(settings, "2026-12-08", datetime(2026, 12, 8, 21, 31, tzinfo=UTC), close=48.0)
    text = (
        "list_date: 2026-12-08\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n"
        'AAA,0.05,"facts: x | sell: close below 40"\n'
    )
    record.store_list(
        d, parse_pick_file(text), datetime(2026, 12, 8, 22, 30, tzinfo=UTC), 99, weekly=False
    )
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 8, 23, tzinfo=UTC), BOOK)
    (check,) = _rows(d, journal_exec.CONDITION)
    assert (check["condition"], check["condition_list_date"]) == ("close below 49", "2026-12-04")
    assert check["state"] == "met"
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    later = _rows(d, journal_exec.CONDITION)[-1]
    assert (later["condition"], later["state"]) == ("close below 40", "not_met")


def test_a_dividend_in_the_window_is_flagged_and_left_out_of_the_medians(
    settings: Settings,
) -> None:
    d = _book(settings)
    known = datetime(2026, 12, 4, 13, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', 'dividend', '2026-12-07', 0.5, ?, ?, 'x', 'action')",
            [known, known],
        )
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    (row,) = _rows(d, journal_exec.SHORTFALL)
    assert row["dividend_in_window"] == 0.5 and "dividend" in str(row["note"])
    view = note_cmd.read_management(journal.rows(d), BOOK, datetime(2026, 12, 9, 22, tzinfo=UTC),
                                    note.NoteConfig())  # fmt: skip
    assert (view.shortfalls, view.unmeasured) == (0, 1)


def test_reconcile_stores_the_brokers_size_for_an_unsized_sent_row(tmp_path: Path) -> None:
    """The real path: `reconcile` reads the broker's order for every logged id."""
    reconcile.note_sent(
        tmp_path, BOOK, OrderRequest("order-a", "AAA", Side.BUY, quantity=10), SENT_AT
    )
    path = tmp_path / reconcile.SENT
    path.write_text(re.sub(r'"quantity": [0-9.]+', '"quantity": null', path.read_text()))

    class _Broker:
        def get_order(self, client_order_id: str) -> Order:
            return _broker_order(quantity=10)

        def fills(self, since: datetime) -> list[Fill]:
            return []

        def open_orders(self) -> list[Order]:
            return []

        def positions(self) -> dict[str, object]:
            return {}

    reconcile.reconcile(_Broker(), tmp_path, BOOK, FILL_AT, 0.0001)  # type: ignore[arg-type]
    (got,) = reconcile.sent_orders(tmp_path, BOOK)
    assert got.quantity == 10
    rows = (tmp_path / reconcile.SIZES).read_text().splitlines()
    assert len(rows) == 1 and '"source": "broker_order"' in rows[0]


@pytest.mark.parametrize("n", [1, 2, 3, 5])
def test_at_hold_days_and_after_n_sessions_give_the_same_count(n: int) -> None:
    stated = journal_exec.parse_condition("close below 33 or at hold_days", n)
    written = journal_exec.parse_condition(f"close below 33 or after {n} sessions")
    assert stated.sessions == written.sessions == n
    entry = date(2026, 12, 3)
    for day in (date(2026, 12, 4), date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)):
        assert journal_exec.condition_state(stated, entry, day, 36.0) == (
            journal_exec.condition_state(written, entry, day, 36.0)
        )
    assert stated.stated_time_exit and not written.stated_time_exit
    assert journal_exec.stated_time_exit_met(written, entry, date(2026, 12, 9)) is None


def test_the_check_row_marks_the_time_exit_as_the_desks_stated_plan(settings: Settings) -> None:
    d = _book(settings, '"facts: x | sell: close below 10, or at hold_days | hold_days: 1"')
    journal_cmd.snapshot_step(settings, lambda: datetime(2026, 12, 9, 22, tzinfo=UTC), BOOK)
    checks = _rows(d, journal_exec.CONDITION)
    assert checks and all("stated_time_exit_met" in c for c in checks)
    assert checks[-1]["stated_time_exit_met"] is True and checks[-1]["state"] == "met"
