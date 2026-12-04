"""The management journal (#3865, PR A): daily snapshots and intervention rows."""

from __future__ import annotations

import json
import threading
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from test_picks import FRI, NOW, _store_with_bars, listing
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters.broker import Fill, OrderRequest, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import Settings
from tradepartner.discovery import nightly as nt
from tradepartner.picks import guard, journal, journal_cmd, reconcile
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PicksConfig

T = datetime(2026, 12, 1, 15, 0, tzinfo=UTC)
BOOK = "slow"


def _dir(s: Settings) -> Path:
    return picks_dir(s, PicksConfig().select(BOOK))


def _buy(
    s: Settings,
    cid: str,
    sym: str,
    side: Side,
    qty: float,
    price: float,
    filled: datetime,
    known: datetime | None = None,
) -> None:
    """One sent order and its fill, stored as `picks run` and `reconcile` would."""
    d = _dir(s)
    reconcile.note_sent(d, BOOK, OrderRequest(cid, sym, side, quantity=qty), filled)
    reconcile.note_fills(
        d,
        BOOK,
        reconcile.sent_orders(d, BOOK),
        [Fill(cid, sym, side, qty, price, filled, "f-" + cid)],
        known or filled,
    )


def _fill(
    sym: str, side: str, qty: float, price: float, day: int, hour: int = 15
) -> journal.FillRow:
    return journal.FillRow(sym, side, qty, price, datetime(2026, 12, day, hour, tzinfo=UTC))


# ---- positions from fills (pure) --------------------------------------------------------


def test_holdings_average_cost_reduce_and_close() -> None:
    fills = [
        _fill("A", "buy", 10, 50, 1),
        _fill("A", "buy", 10, 60, 2),
        _fill("A", "sell", 5, 70, 3),
        _fill("B", "buy", 4, 10, 1),
        _fill("B", "sell", 4, 12, 2),
    ]
    h = journal.holdings(fills, None, date(2026, 12, 4))
    assert set(h) == {"A"}
    assert h["A"].shares == 15 and h["A"].avg_cost == pytest.approx(55.0)
    assert h["A"].entry_at == datetime(2026, 12, 1, 15, tzinfo=UTC)


def test_holdings_reopen_after_close_and_short_cross() -> None:
    fills = [
        _fill("A", "buy", 10, 50, 1),
        _fill("A", "sell", 10, 55, 2),
        _fill("A", "buy", 3, 40, 3),
        _fill("S", "buy", 5, 20, 1),
        _fill("S", "sell", 8, 25, 2),  # crosses zero: short 3 opened at 25
    ]
    h = journal.holdings(fills, None, date(2026, 12, 4))
    assert h["A"].shares == 3 and h["A"].avg_cost == 40
    assert h["A"].entry_at == datetime(2026, 12, 3, 15, tzinfo=UTC)
    assert h["S"].shares == pytest.approx(-3) and h["S"].avg_cost == 25
    assert h["S"].entry_at == datetime(2026, 12, 2, 15, tzinfo=UTC)


def test_holdings_apply_a_split_that_went_ex_after_the_fill() -> None:
    fills = [_fill("A", "buy", 10, 100, 1)]
    h = journal.holdings(fills, {"A": [(date(2026, 12, 3), 2.0)]}, date(2026, 12, 4))
    assert h["A"].shares == 20 and h["A"].avg_cost == 50
    not_yet = journal.holdings(fills, {"A": [(date(2026, 12, 3), 2.0)]}, date(2026, 12, 2))
    assert not_yet["A"].shares == 10


def test_cash_from_fills() -> None:
    fills = [_fill("A", "buy", 10, 50, 1), _fill("A", "sell", 4, 60, 2)]
    assert journal.cash_from_fills(1000.0, fills) == pytest.approx(1000 - 500 + 240)


# ---- snapshot (store edge) --------------------------------------------------------------


def _book_with_one_buy(s: Settings) -> None:
    _store_with_bars(s, ["AAA"])
    d = _dir(s)
    guard.append(d, BOOK, "equity", datetime(2026, 12, 1, 14, 0, tzinfo=UTC), equity=10_000.0)
    _buy(s, "o1", "AAA", Side.BUY, 20.0, 49.0, datetime(2026, 12, 2, 14, 35, tzinfo=UTC))


def test_snapshot_records_positions_and_book(settings: Settings) -> None:
    _book_with_one_buy(settings)
    wrote, line = journal_cmd.write_snapshot(settings, BOOK, NOW)
    assert wrote and "2026-12-04" in line
    (row,) = [r for r in journal.rows(_dir(settings)) if r["row"] == "snapshot"]
    assert row["session"] == "2026-12-04" and row["known_at"] == NOW.isoformat()
    assert row["cash"] == pytest.approx(10_000 - 20 * 49.0)
    assert row["equity"] == pytest.approx(10_000 - 980 + 20 * 50.0)
    assert row["n_names"] == 1 and row["largest_weight_share"] == 1.0
    assert row["gross_exposure"] == pytest.approx(1000 / 10_020, abs=1e-5)
    assert row["net_exposure"] == row["gross_exposure"]
    assert row["broker_equity"] == 10_000.0
    (pos,) = row["positions"]  # type: ignore[misc]
    assert pos["symbol"] == "AAA" and pos["shares"] == 20.0
    assert pos["entry_date"] == "2026-12-02" and pos["entry_price"] == 49.0
    assert pos["days_held"] == 2  # Dec 3 and Dec 4
    assert pos["unrealized_pnl"] == pytest.approx(20.0)
    assert pos["weight"] == pytest.approx(1000 / 10_020, abs=1e-5)
    assert pos["mark"] == 50.0 and pos["mark_session"] == "2026-12-04"


def test_a_rerun_the_same_session_appends_nothing(settings: Settings) -> None:
    _book_with_one_buy(settings)
    assert journal_cmd.write_snapshot(settings, BOOK, NOW)[0]
    wrote, line = journal_cmd.write_snapshot(settings, BOOK, NOW + timedelta(hours=1))
    assert not wrote and "already written" in line
    assert len(journal.rows(_dir(settings))) == 1


def test_snapshot_ignores_what_it_could_not_know_yet(settings: Settings) -> None:
    """No look-ahead: a fill recorded after the snapshot time and a bar restated after it
    change nothing."""
    _book_with_one_buy(settings)
    _buy(
        settings,
        "o2",
        "AAA",
        Side.BUY,
        100.0,
        50.0,
        datetime(2026, 12, 3, 15, 0, tzinfo=UTC),
        known=NOW + timedelta(hours=2),
    )
    later = NOW + timedelta(hours=1)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO prices_daily (security_id, session, open, high, low, close, volume, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', '2026-12-04', 50, 51, 49, 999, 1000000, ?, ?, 'x', 'bar')",
            [later, later],
        )
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row,) = journal.rows(_dir(settings))
    (pos,) = row["positions"]  # type: ignore[misc]
    assert pos["shares"] == 20.0 and pos["mark"] == 50.0


def test_snapshot_without_a_start_equity_says_so_and_has_no_equity(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    _buy(settings, "o1", "AAA", Side.BUY, 20.0, 49.0, datetime(2026, 12, 2, 14, 35, tzinfo=UTC))
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row,) = journal.rows(_dir(settings))
    assert row["equity"] is None and row["cash"] is None
    assert "no equity reading" in str(row["equity_note"])
    assert row["positions"][0]["weight"] is None and row["positions"][0]["shares"] == 20.0  # type: ignore[index]


def test_a_book_with_no_fills_still_gets_a_snapshot(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    guard.append(
        _dir(settings), BOOK, "equity", datetime(2026, 12, 3, 14, tzinfo=UTC), equity=9_000.0
    )
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row,) = journal.rows(_dir(settings))
    assert row["n_names"] == 0 and row["equity"] == 9_000.0 and row["positions"] == []


def test_a_torn_fills_file_fails_the_snapshot_loudly(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    d = _dir(settings)
    d.mkdir(parents=True, exist_ok=True)
    (d / reconcile.FILLS).write_text('{"book": "slow", "quant\n')
    with pytest.raises(RecordError, match="torn"):
        journal_cmd.write_snapshot(settings, BOOK, NOW)


# ---- the file: chain, lock, never raising in the run path -------------------------------


def test_two_overlapping_writers_write_one_row_and_keep_the_chain(tmp_path: Path) -> None:
    wrote: list[bool] = []

    def go() -> None:
        wrote.append(journal.note(tmp_path, BOOK, journal.SKEPTIC_CUT, T, key="same", symbol="X"))

    threads = [threading.Thread(target=go) for _ in range(12)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert sum(wrote) == 1
    assert len(journal.rows(tmp_path)) == 1
    distinct = [
        threading.Thread(target=journal.note, args=(tmp_path, BOOK, "x", T, f"k{i}"))
        for i in range(12)
    ]
    for th in distinct:
        th.start()
    for th in distinct:
        th.join()
    assert len(journal.rows(tmp_path)) == 13  # chain verified by `rows`


def test_a_damaged_journal_never_raises_in_the_run_path_but_fails_the_nightly(
    settings: Settings,
) -> None:
    _book_with_one_buy(settings)
    d = _dir(settings)
    assert journal.note(d, BOOK, journal.SKEPTIC_CUT, T, symbol="X")
    path = journal.journal_path(d)
    path.write_text(path.read_text().replace('"X"', '"Y"'))
    assert journal.note(d, BOOK, journal.SKEPTIC_CUT, T, symbol="Z") is False
    guard.append(d, BOOK, "stop", T, reason="by hand")  # the guard row still lands
    assert guard.rows(d, BOOK)[-1]["type"] == "stop"
    with pytest.raises(RuntimeError, match="journal"):
        journal_cmd.snapshot_step(settings, lambda: NOW, BOOK)


# ---- interventions ----------------------------------------------------------------------


def test_guard_actions_become_intervention_rows_with_codes(tmp_path: Path) -> None:
    guard.append(tmp_path, BOOK, "equity", T, equity=100.0)
    guard.append(tmp_path, BOOK, "run_start", T, run_id="r")
    guard.append(tmp_path, BOOK, "engage", T, cause=guard.DRAWDOWN, reason="down 12%")
    guard.append(tmp_path, BOOK, "engage", T, cause=guard.HARD_LOSS, reason="down 21%")
    guard.append(tmp_path, BOOK, "stop", T, reason="by hand")
    guard.append(tmp_path, BOOK, "liq_capped", T, symbol="AAA", attempts=20)
    guard.append(tmp_path, BOOK, "resume", T, reason="checked", equity=90.0)
    got = [(r["code"], r.get("symbol")) for r in journal.rows(tmp_path)]
    assert got == [
        ("guard_drawdown", None),
        ("guard_hard_loss", None),
        ("guard_manual", None),
        ("guard_liq_capped", "AAA"),
        ("guard_resume", None),
    ]
    assert all(r["book"] == BOOK and r["known_at"] == T.isoformat() for r in journal.rows(tmp_path))


def test_note_plan_codes_each_exit_and_cut_once(tmp_path: Path) -> None:
    kw = dict(
        list_date=FRI,
        session=date(2026, 12, 7),
        picks=[("KEEP", 0.1), ("OLD", 0.1), ("ZERO", 0.0), ("FLIP", -0.1), ("FLIP2", 0.1)],
        cuts=["CUT", "KEEP"],
        aged=["OLD"],
        closes=[
            ("KEEP", "sell"),
            ("OLD", "sell"),
            ("GONE", "sell"),
            ("ZERO", "cover"),
            ("FLIP", "sell"),
            ("FLIP2", "cover"),
        ],
    )
    assert journal.note_plan(tmp_path, BOOK, NOW, **kw) == 7  # type: ignore[arg-type]
    assert journal.note_plan(tmp_path, BOOK, NOW, **kw) == 0  # type: ignore[arg-type]
    codes = {(r.get("symbol"), r["code"]) for r in journal.rows(tmp_path)}
    assert codes == {
        ("CUT", "skeptic_cut"),
        ("KEEP", "rebalance_trim"),
        ("OLD", "aged_out"),
        ("GONE", "dropped_from_list"),
        ("ZERO", "dropped_from_list"),
        ("FLIP", "side_flip"),
        ("FLIP2", "side_flip"),
    }


def _app(settings: Settings) -> tuple[object, FakeBroker]:
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=lambda s, c, b: broker)
    return app, broker


def test_a_refused_real_run_is_journaled_with_its_lines_and_a_dry_run_is_not(
    settings: Settings, tmp_path: Path
) -> None:
    _store_with_bars(settings, ["AAA"])
    app, _ = _app(settings)
    f = tmp_path / "list.txt"
    f.write_text(listing("ZZZ,0.05,x"))  # no such ticker: the list is refused
    run = ["picks", "run", "--file", str(f)]
    assert CliRunner().invoke(app, run).exit_code != 0  # type: ignore[arg-type]
    assert journal.rows(_dir(settings)) == []
    real = CliRunner().invoke(app, [*run, "--no-dry-run"])  # type: ignore[arg-type]
    assert real.exit_code != 0
    codes = [r["code"] for r in journal.rows(_dir(settings))]
    assert codes == ["refused_list", "guard_run_failed"]
    assert journal.rows(_dir(settings))[0]["lines"]
    again = CliRunner().invoke(app, [*run, "--no-dry-run"])  # type: ignore[arg-type]
    assert again.exit_code != 0
    assert journal.rows(_dir(settings))[-1]["code"] == "refused_gate"


def test_a_real_run_journals_the_cut_and_the_ledger_still_records(
    settings: Settings, tmp_path: Path
) -> None:
    _store_with_bars(settings, ["AAA", "BBB"])
    app, broker = _app(settings)
    f = tmp_path / "list.txt"
    f.write_text(
        "list_date: 2026-12-04\nmodel: m1\nprompt_version: p1\nhorizon: 5\ncomparison: SPY\n"
        "candidates: AAA, BBB\ncuts: BBB\nticker,weight,reason,probability\nAAA,0.05,x,0.6\n"
    )
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])  # type: ignore[arg-type]
    assert res.exit_code == 0, res.output
    got = {
        (r["code"], r.get("symbol"))
        for r in journal.rows(_dir(settings))
        if r["row"] == "intervention"
    }
    assert got == {("skeptic_cut", "BBB")}
    assert len(broker.open_orders()) == 1


# ---- nightly ----------------------------------------------------------------------------


def test_the_nightly_has_a_journal_step_per_book_and_a_rerun_adds_nothing(
    settings: Settings,
) -> None:
    _book_with_one_buy(settings)
    out: list[str] = []
    res = nt.nightly(settings, lambda: NOW, out.append)
    names = [r.name for r in res]
    assert "journal slow" in names and names.index("journal slow") < names.index("backup records")
    assert next(r for r in res if r.name == "journal slow").ok, out
    n = len(journal.rows(_dir(settings)))
    nt.nightly(settings, lambda: NOW + timedelta(minutes=5), lambda _: None)
    rows = journal.rows(_dir(settings))
    assert len(rows) == n  # the snapshot, plus #3887's execution and condition rows
    assert [r["row"] for r in rows].count("snapshot") == 1
    assert (
        json.loads(journal.journal_path(_dir(settings)).read_text().splitlines()[0])["row"]
        == "snapshot"
    )


def test_a_book_never_started_writes_no_file(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    wrote, line = journal_cmd.write_snapshot(settings, BOOK, NOW)
    assert not wrote and "not started" in line
    assert not journal.journal_path(_dir(settings)).exists()


@pytest.mark.parametrize("junk", ['"x"', "[1]", "null", "{not json"])
def test_junk_in_the_journal_never_stops_the_run_path(tmp_path: Path, junk: str) -> None:
    journal.journal_path(tmp_path).write_text(junk + "\n")
    assert journal.note(tmp_path, BOOK, "x", T) is False
    assert journal.note_plan(tmp_path, BOOK, T, list_date=FRI, session=FRI, picks=[], cuts=["A"],
                             closes=[], aged=[]) == 0  # fmt: skip
    guard.append(tmp_path, BOOK, "stop", T, reason="r")
    guard.append(tmp_path, BOOK, "engage", T, cause="drawdown", reason="r")
    assert [r["type"] for r in guard.rows(tmp_path, BOOK)] == ["stop", "engage"]
    assert journal.note_guard(tmp_path, BOOK, "stop", T, {}) is False


def test_a_late_rerun_does_not_count_the_next_sessions_fills(settings: Settings) -> None:
    _book_with_one_buy(settings)
    _buy(settings, "o2", "AAA", Side.BUY, 100.0, 50.0, datetime(2026, 12, 7, 14, 35, tzinfo=UTC))
    late = datetime(2026, 12, 7, 15, 0, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:  # the Dec 4 bars exist; nothing newer
        assert conn.execute("select max(session) from prices_daily").fetchone()[0] == FRI  # type: ignore[index]
    journal_cmd.write_snapshot(settings, BOOK, late)
    (row,) = journal.rows(_dir(settings))
    assert row["session"] == "2026-12-04" and row["positions"][0]["shares"] == 20.0  # type: ignore[index]
    assert row["cash"] == pytest.approx(10_000 - 980)


def test_a_missing_bar_on_a_split_day_does_not_double_the_value(settings: Settings) -> None:
    """The mark is the last close before the ex-date; shares are already split-adjusted."""
    _book_with_one_buy(settings)
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("DELETE FROM prices_daily WHERE session = '2026-12-04'")
        cols = [r[0] for r in conn.execute("DESCRIBE corporate_actions").fetchall()]
        row = {
            "security_id": "AAA", "action_type": "split", "ex_date": FRI, "ratio_or_amount": 2.0,
            "known_at": stamp, "ingested_at": stamp, "source": "x", "provenance": "action",
        }  # fmt: skip
        have = {c: row[c] for c in cols if c in row}
        marks = ", ".join("?" * len(have))
        conn.execute(
            f"INSERT INTO corporate_actions ({', '.join(have)}) VALUES ({marks})",
            list(have.values()),
        )
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row_,) = journal.rows(_dir(settings))
    (pos,) = row_["positions"]  # type: ignore[misc]
    assert pos["shares"] == 40.0 and pos["mark"] == 25.0 and pos["mark_session"] == "2026-12-03"
    assert row_["equity"] == pytest.approx(10_000 - 980 + 40 * 25.0)


def test_a_refusal_before_the_gate_and_a_stop_before_the_run_start_are_journaled(
    settings: Settings, tmp_path: Path
) -> None:
    from tradepartner.picks import commands

    _store_with_bars(settings, ["AAA"])
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))

    class AlpacaPaperCredentialsError(Exception):
        pass

    def no_keys(s: Settings, c: object, b: str) -> object:
        raise AlpacaPaperCredentialsError("missing ALPACA_PAPER_API_KEY")

    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=no_keys)  # type: ignore[arg-type]
    run = ["picks", "run", "--file", str(f)]
    assert CliRunner().invoke(app, [*run, "--no-dry-run"]).exit_code != 0
    (r1,) = journal.rows(_dir(settings))
    assert r1["code"] == "refused_gate" and "ALPACA_PAPER_API_KEY" in str(r1["lines"])
    assert CliRunner().invoke(app, run).exit_code != 0  # a dry run adds nothing
    assert len(journal.rows(_dir(settings))) == 1
    assert commands is not None


def test_a_stored_split_with_ratio_zero_is_no_split_and_raises_nothing(settings: Settings) -> None:
    _book_with_one_buy(settings)
    stamp = datetime(2026, 12, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        cols = [r[0] for r in conn.execute("DESCRIBE corporate_actions").fetchall()]
        row = {
            "security_id": "AAA", "action_type": "split", "ex_date": date(2026, 12, 3),
            "ratio_or_amount": 0.0, "known_at": stamp, "ingested_at": stamp,
            "source": "x", "provenance": "action",
        }  # fmt: skip
        have = {c: row[c] for c in cols if c in row}
        marks = ", ".join("?" * len(have))
        conn.execute(
            f"INSERT INTO corporate_actions ({', '.join(have)}) VALUES ({marks})",
            list(have.values()),
        )
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row_,) = journal.rows(_dir(settings))
    assert row_["positions"][0]["shares"] == 20.0  # type: ignore[index]
    assert row_["positions"][0]["mark"] == 50.0  # type: ignore[index]


def test_a_ledger_refusal_before_the_list_is_stored_is_journaled_once_without_the_switch(
    settings: Settings, tmp_path: Path
) -> None:
    _store_with_bars(settings, ["AAA"])
    app, _ = _app(settings)
    f = tmp_path / "list.txt"
    f.write_text(  # ledger fields without a probability: refused by the ledger check
        "list_date: 2026-12-04\nmodel: m1\nprompt_version: p1\nhorizon: 5\ncomparison: SPY\n"
        "ticker,weight,reason\nAAA,0.05,x\n"
    )
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])  # type: ignore[arg-type]
    assert res.exit_code != 0 and "probability" in res.output
    d = _dir(settings)
    assert [r["code"] for r in journal.rows(d)] == ["refused_list"]
    types = [r["type"] for r in guard.rows(d, BOOK)]
    assert "engage" not in types and types[-1] == "run_end"
    assert not guard.derive(guard.rows(d, BOOK), guard.GuardConfig()).engaged


def test_snapshot_never_marks_with_a_close_from_before_the_entry(settings: Settings) -> None:
    """The bar for the entry session is not in the store yet: the last close is the day
    before the fill. The position is left unmarked with a note, not marked with that close."""
    _store_with_bars(settings, ["AAA"])
    d = _dir(settings)
    guard.append(d, BOOK, "equity", datetime(2026, 12, 1, 14, 0, tzinfo=UTC), equity=10_000.0)
    _buy(settings, "o1", "AAA", Side.BUY, 20.0, 49.0, datetime(2026, 12, 4, 14, 35, tzinfo=UTC))
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("DELETE FROM prices_daily WHERE session = '2026-12-04'")
    wrote, _ = journal_cmd.write_snapshot(settings, BOOK, NOW)
    assert wrote
    (row,) = [r for r in journal.rows(d) if r["row"] == "snapshot"]
    (pos,) = row["positions"]  # type: ignore[misc]
    assert pos["mark"] is None and pos["mark_session"] is None
    assert row["equity"] is None
    assert "before its entry 2026-12-04" in str(row["equity_note"])


def test_snapshot_marks_a_close_on_the_entry_session(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"])
    d = _dir(settings)
    guard.append(d, BOOK, "equity", datetime(2026, 12, 1, 14, 0, tzinfo=UTC), equity=10_000.0)
    _buy(settings, "o1", "AAA", Side.BUY, 20.0, 49.0, datetime(2026, 12, 4, 14, 35, tzinfo=UTC))
    journal_cmd.write_snapshot(settings, BOOK, NOW)
    (row,) = [r for r in journal.rows(d) if r["row"] == "snapshot"]
    (pos,) = row["positions"]  # type: ignore[misc]
    assert pos["mark"] == 50.0 and pos["mark_session"] == "2026-12-04"
