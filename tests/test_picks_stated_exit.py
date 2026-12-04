"""Each pick's stated hold and checkable sell condition, enforced (#3941), and `picks manage`.

The NTSK case from the 12-04 sandbox: a fast-book pick stating `sell: close below 33.00, or at
hold_days | hold_days: 3`, still on the list after its close fell below 33. Only FakeBroker
orders, never a real one."""

from __future__ import annotations

from datetime import UTC, date, datetime
from pathlib import Path

import duckdb
import pytest
from test_picks import NOW, _store_with_bars, listing
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters.broker import OrderRequest, PositionIntent, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import Settings
from tradepartner.picks import journal, reconcile, record, stated_exit
from tradepartner.picks.commands import stated_exits
from tradepartner.picks.rules import Pick, PickList

NTSK = "8-K results | sell: close below 33.00, or at hold_days | hold_days: 3 | event: Q3"
JUNK = "8-K results | sell: close below 33.00 or on bad news | event: Q3"
FRI = date(2026, 12, 4)


def plist(day: date, *rows: tuple[str, float, str]) -> PickList:
    at = datetime(day.year, day.month, day.day, 22, 0, tzinfo=UTC)
    return PickList(day, tuple(Pick(t, w, r) for t, w, r in rows), "m", "p", known_at=at)


# --- pure -------------------------------------------------------------------------------


def test_a_close_below_the_stated_price_is_a_sell_condition() -> None:
    lists = [plist(date(2026, 12, 3), ("NTSK", 0.05, NTSK)), plist(FRI, ("NTSK", 0.05, NTSK))]
    due = stated_exit.due_exits(lists, FRI, {"NTSK": {FRI: 32.5}}, {})
    assert due["NTSK"].code == stated_exit.SELL_CONDITION and due["NTSK"].on == FRI
    assert stated_exit.due_exits(lists, FRI, {"NTSK": {FRI: 36.0}}, {}) == {}


def test_the_stated_hold_counts_completed_sessions_after_entry() -> None:
    # listed 12-02, entered 12-03: 12-04 (1), 12-07 (2), 12-08 (3) -> due at the 12-08 close
    days = [date(2026, 12, 2), date(2026, 12, 3), FRI, date(2026, 12, 7), date(2026, 12, 8)]
    lists = [plist(d, ("NTSK", 0.05, NTSK)) for d in days]
    high = {"NTSK": dict.fromkeys(days, 40.0)}
    assert stated_exit.due_exits(lists[:4], date(2026, 12, 7), high, {}) == {}
    due = stated_exit.due_exits(lists, date(2026, 12, 8), high, {})
    assert due["NTSK"].code == stated_exit.STATED_HOLD and due["NTSK"].on == date(2026, 12, 8)


def test_a_hold_days_without_the_clause_is_still_the_stated_hold() -> None:
    reason = "x | sell: close below 33 or on bad news | hold_days: 1"
    lists = [plist(date(2026, 12, 2), ("A", 0.05, reason)), plist(FRI, ("A", 0.05, reason))]
    due = stated_exit.due_exits(lists, FRI, {"A": {FRI: 40.0}}, {})
    assert due["A"].code == stated_exit.STATED_HOLD


def test_an_unparseable_condition_does_nothing() -> None:
    lists = [plist(date(2026, 12, 3), ("A", 0.05, JUNK)), plist(FRI, ("A", 0.05, JUNK))]
    assert stated_exit.due_exits(lists, FRI, {"A": {FRI: 1.0}}, {}) == {}


def test_a_split_since_the_condition_was_written_leaves_the_price_clause_unchecked() -> None:
    lists = [plist(date(2026, 12, 3), ("A", 0.05, NTSK)), plist(FRI, ("A", 0.05, NTSK))]
    assert stated_exit.due_exits(lists, FRI, {"A": {FRI: 16.0}}, {"A": {FRI: 2.0}}) == {}


def test_a_list_dated_that_day_does_not_set_that_days_terms() -> None:
    # the condition is first written on the 12-04 list: it applies from 12-07, not to 12-04
    lists = [plist(date(2026, 12, 3), ("A", 0.05, "x")), plist(FRI, ("A", 0.05, NTSK))]
    assert stated_exit.due_exits(lists, FRI, {"A": {FRI: 1.0}}, {}) == {}


def test_a_name_off_the_newest_list_or_on_the_other_side_starts_again() -> None:
    old = plist(date(2026, 12, 2), ("A", 0.05, NTSK))
    gap = plist(date(2026, 12, 3), ("B", 0.05, "x"))
    assert stated_exit.entry_session([old, gap, plist(FRI, ("A", 0.05, NTSK))], "A") == (
        date(2026, 12, 7),
        False,
    )
    flip = [old, plist(date(2026, 12, 3), ("A", -0.05, NTSK))]
    assert stated_exit.entry_session(flip, "A") == (FRI, True)


def test_a_condition_once_met_keeps_the_name_out_while_the_list_names_it() -> None:
    days = [date(2026, 12, 2), date(2026, 12, 3), FRI]
    lists = [plist(d, ("A", 0.05, "x | sell: close below 33")) for d in days]
    closes = {"A": {date(2026, 12, 3): 32.0, FRI: 40.0}}  # met 12-03, recovered 12-04
    assert stated_exit.due_exits(lists, FRI, closes, {})["A"].on == date(2026, 12, 3)


# --- store edge: closes as known by the run (no look-ahead) ------------------------------


def _set_close(settings: Settings, day: date, close: float, known: datetime) -> None:
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, volume, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', ?, 50, 51, 30, ?, 1000000, ?, ?, 'x', 'bar')",
            [day, close, known, known],
        )


def test_a_close_known_only_after_the_run_never_fires(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    lists = [plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)), plist(FRI, ("AAA", 0.05, NTSK))]
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 5, 12, 0, tzinfo=UTC))  # a later fix
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        assert stated_exits(conn, lists, FRI, NOW) == {}
        later = stated_exits(conn, lists, FRI, datetime(2026, 12, 5, 13, 0, tzinfo=UTC))
    assert later["AAA"].code == stated_exit.SELL_CONDITION


# --- commands, with FakeBroker ----------------------------------------------------------


class Fast:
    """The fast book on one FakeBroker and a tmp store."""

    def __init__(self, settings: Settings, tmp_path: Path) -> None:
        _store_with_bars(settings, ["AAA", "BBB"])
        self.settings = settings
        self.broker = FakeBroker(
            clock=lambda: NOW,
            price_of=lambda s: 50.0,
            auto_fill=False,
            assets=FakeBroker.active_assets("AAA", "BBB"),
            paper=True,
        )
        self.dir = tmp_path / "data" / "picks" / "fast"
        self.now = NOW
        self.app = cli.make_app(
            settings=lambda: settings, clock=lambda: self.now, broker=lambda s, c, b: self.broker
        )
        self.file = tmp_path / "list.txt"

    def hold(self, sym: str, qty: float) -> None:
        req = OrderRequest(f"seed-{sym}", sym, Side.BUY, quantity=qty,
                           position_intent=PositionIntent.BUY_TO_OPEN)  # fmt: skip
        self.broker.submit(req)
        self.broker.simulate_fill(req.client_order_id)
        reconcile.note_sent(self.dir, "fast", req, NOW)
        record.note_opened(self.dir, "main", sym, NOW)

    def stored(self, listing_: PickList) -> None:
        assert listing_.known_at is not None
        record.store_list(self.dir, listing_, listing_.known_at, 130, weekly=False)

    def invoke(self, *args: str) -> tuple[int, str]:
        r = CliRunner().invoke(self.app, ["picks", *args])
        return r.exit_code, r.output

    def run(self, *rows: str, send: bool = True) -> tuple[int, str]:
        self.file.write_text(listing(*rows))
        flags = ["--no-dry-run"] if send else []
        return self.invoke("run", "--book", "fast", "--file", str(self.file), *flags)

    def orders(self) -> dict[tuple[str, Side], float | None]:
        return {
            (o.symbol, o.side): o.quantity or o.notional
            for o in self.broker.open_orders()
            if not o.client_order_id.startswith("seed-")
        }


def test_ntsk_below_its_stated_close_is_sold_not_topped_up(
    settings: Settings, tmp_path: Path
) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    code, out = f.run(f'AAA,0.05,"{NTSK}"')
    assert code == 0, out
    assert "AAA: sell_condition" in out and "sent sell AAA" in out
    assert f.orders() == {("AAA", Side.SELL): 10.0}
    codes = [r["code"] for r in journal.rows(f.dir) if r.get("symbol") == "AAA"]
    assert journal.SELL_CONDITION in codes


def test_ntsk_past_its_stated_hold_is_sold(settings: Settings, tmp_path: Path) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    for d in (date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2), date(2026, 12, 3)):
        f.stored(plist(d, ("AAA", 0.05, NTSK)))  # entered 12-01; 3 sessions held by 12-04
    code, out = f.run(f'AAA,0.05,"{NTSK}"')
    assert code == 0 and "AAA: stated_hold" in out, out
    assert f.orders() == {("AAA", Side.SELL): 10.0}
    codes = [r["code"] for r in journal.rows(f.dir) if r.get("symbol") == "AAA"]
    assert journal.STATED_HOLD in codes


def test_an_unparseable_condition_keeps_todays_top_up(settings: Settings, tmp_path: Path) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, JUNK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    code, out = f.run(f'AAA,0.05,"{JUNK}"')
    assert code == 0 and "sent buy AAA" in out, out
    assert list(f.orders()) == [("AAA", Side.BUY)]


@pytest.mark.parametrize("send", [False, True])
def test_manage_with_no_list_sells_only_the_due_names(
    settings: Settings, tmp_path: Path, send: bool
) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.hold("BBB", 4.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK), ("BBB", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))  # AAA only
    code, out = f.invoke("manage", "--book", "fast", *(["--no-dry-run"] if send else []))
    assert code == 0, out
    assert "AAA: sell_condition" in out and "BBB" not in out
    if send:
        assert "sent sell AAA" in out and f.orders() == {("AAA", Side.SELL): 10.0}
        again = f.invoke("manage", "--book", "fast", "--no-dry-run")
        assert again[0] == 0 and f.orders() == {("AAA", Side.SELL): 10.0}  # same id, no new
    else:
        assert "would sell AAA" in out and f.orders() == {}
        assert not (f.dir / journal.JOURNAL).exists() or all(
            r.get("code") != journal.SELL_CONDITION for r in journal.rows(f.dir)
        )


def test_manage_with_nothing_due_sends_nothing(settings: Settings, tmp_path: Path) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "nothing due" in out and f.orders() == {}, out


def test_manage_closes_a_name_past_the_profile_limit(settings: Settings, tmp_path: Path) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    for d in (date(2026, 11, 27), date(2026, 11, 30), date(2026, 12, 1), date(2026, 12, 2)):
        f.stored(plist(d, ("AAA", 0.05, "no terms")))  # entered 11-30; 5 sessions by 12-07
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "held 5 sessions" in out and f.orders() == {("AAA", Side.SELL): 10.0}


def test_manage_refuses_after_the_open_without_stopping_the_book(
    settings: Settings, tmp_path: Path
) -> None:
    from tradepartner.picks import guard

    f = Fast(settings, tmp_path)
    f.now = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)  # 10:00 New York, Monday
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 1 and "has opened" in out
    assert not guard.derive(guard.rows(f.dir, "fast"), guard.GuardConfig()).engaged


def test_manage_honours_the_kill_switch(settings: Settings, tmp_path: Path) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    assert f.invoke("stop", "--book", "fast", "--reason", "away")[0] == 0
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 1 and "ENGAGED (manual)" in out and f.orders() == {}


def test_the_ledger_horizon_is_the_picks_stated_hold(settings: Settings, tmp_path: Path) -> None:
    from tradepartner.picks import ledger as lg

    f = Fast(settings, tmp_path)
    code, out = f.run(f'AAA,0.05,"{NTSK}"', 'BBB,0.05,"no terms"')
    assert code == 0, out
    rows = {p.ticker: p for p in lg.predictions(f.dir)}
    assert rows["AAA"].horizon == 4 and rows["BBB"].horizon == 1  # BBB: the profile default
    assert rows["AAA"].sell_condition == "close below 33.00, or at hold_days"


def test_the_ledger_horizon_ends_on_the_close_the_stated_hold_is_due() -> None:
    from tradepartner.picks import ledger as lg

    days = [FRI, *(date(2026, 12, d) for d in (7, 8, 9, 10))]
    lists = [plist(d, ("A", 0.05, NTSK)) for d in days]
    due = stated_exit.due_exits(lists, date(2026, 12, 10), {"A": {}}, {})
    assert lg.exit_session(FRI, 3 + 1)[1] == due["A"].on == date(2026, 12, 10)


@pytest.mark.parametrize(
    ("codes", "kind"),
    [(["sell_condition"], "stated_condition"), (["stated_hold"], "stated_hold"),
     (["liquidation", "sell_condition"], "liquidation")],
)  # fmt: skip
def test_the_journal_classes_the_enforced_exits(codes: list[str], kind: str) -> None:
    from tradepartner.picks import journal_exec

    assert journal_exec.exit_kind(codes, journal_exec.NOT_MET) == kind


def test_the_score_drops_what_the_run_closed(settings: Settings, tmp_path: Path) -> None:
    from tradepartner.picks.commands import stated_drops
    from tradepartner.picks.rules import effective_targets

    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    assert f.run(f'AAA,0.05,"{NTSK}"')[0] == 0
    lists = record.stored_lists(f.dir)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        drops = stated_drops(conn, lists, NOW)
    assert drops == [set(), {"AAA"}]
    assert effective_targets(lists, 5, drops)[-1] == {}


def test_a_backfill_does_not_record_a_stated_exit_as_a_traded_keep(
    settings: Settings, tmp_path: Path
) -> None:
    from tradepartner.picks import ledger as lg

    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    assert f.run(f'AAA,0.05,"{NTSK}"')[0] == 0
    (f.dir / lg.PREDICTIONS).unlink()
    code, out = f.invoke("predict", "--book", "fast", "--backfill")
    assert code == 0, out
    row = next(p for p in lg.predictions(f.dir) if p.asof == FRI and p.ticker == "AAA")
    assert not row.traded and row.order_ids == ()


def test_manage_leaves_off_list_and_other_side_names_alone(
    settings: Settings, tmp_path: Path
) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.hold("BBB", 4.0)
    # AAA is not on the newest list; BBB is named short while the book is long
    f.stored(plist(date(2026, 12, 3), ("BBB", -0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "nothing due" in out and f.orders() == {}, out
    assert "AAA: held, not on the newest list" in out and "BBB: held, not on the newest" in out


def test_manage_covers_a_short_at_its_condition(settings: Settings, tmp_path: Path) -> None:
    from tradepartner.adapters.broker import Asset

    f = Fast(settings, tmp_path)
    f.broker.set_asset("AAA", Asset(True, True, "active", None, True, True, True))
    req = OrderRequest("seed-AAA", "AAA", Side.SELL, quantity=4.0,
                       position_intent=PositionIntent.SELL_TO_OPEN)  # fmt: skip
    f.broker.submit(req)
    f.broker.simulate_fill(req.client_order_id)
    reconcile.note_sent(f.dir, "fast", req, NOW)
    record.note_opened(f.dir, "main", "AAA", NOW)
    f.stored(plist(date(2026, 12, 3), ("AAA", -0.05, "x | sell: close above 60")))
    _set_close(settings, FRI, 61.0, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "sent cover AAA" in out, out
    assert f.orders() == {("AAA", Side.BUY): 4.0}


def test_a_refused_real_manage_run_engages_run_failed(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks import guard, manage

    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    monkeypatch.setattr(manage, "open_window", lambda conn, book_id: object())
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 1 and "open paper window" in out and "run_failed" in out, out
    state = guard.derive(guard.rows(f.dir, "fast"), guard.GuardConfig())
    assert state.engaged and state.cause == guard.RUN_FAILED
    assert f.orders() == {}


def test_manage_after_picks_run_in_one_session_sends_one_order_per_name(
    settings: Settings, tmp_path: Path
) -> None:
    f = Fast(settings, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(settings, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    assert f.run(f'AAA,0.05,"{NTSK}"')[0] == 0
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "already sent" in out, out
    sells = [o for o in f.broker.open_orders() if o.symbol == "AAA" and o.side is Side.SELL]
    assert len(sells) == 1


def test_manage_reads_the_store_while_another_process_holds_the_write_lock(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#3943: the stated-exit reads go through `read_store`, so they wait for the holder and
    refuse as a busy store (no traceback, no kill switch) rather than crash on the lock."""
    from test_picks_store_busy import release, store_locked, waiting

    from tradepartner.picks import commands

    s = waiting(settings, 1)
    f = Fast(s, tmp_path)
    f.hold("AAA", 10.0)
    f.stored(plist(date(2026, 12, 3), ("AAA", 0.05, NTSK)))
    _set_close(s, FRI, 32.5, datetime(2026, 12, 4, 21, 45, tzinfo=UTC))
    with store_locked(s.store.path) as proc:
        # skip the gate (it already reads through read_store) so the run reaches the new read
        monkeypatch.setattr(commands, "_gate", lambda *a, **k: False)
        code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
        monkeypatch.undo()
        assert code == 1 and "the store is busy" in out, out
        assert "Traceback" not in out and "IO Error" not in out
        assert f.orders() == {}
        release(proc)
    code, out = f.invoke("manage", "--book", "fast", "--no-dry-run")
    assert code == 0 and "sent sell AAA" in out, out
