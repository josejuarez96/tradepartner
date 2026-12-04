"""The management journal, part B (#3870): risk at decision time, trade path at resolution,
return on invested capital, the weekly note's management section."""

from __future__ import annotations

import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from test_picks import FRI, NOW, listing
from test_prediction_ledger import (
    BIG,
    SECTOR,
    UP,
    _no_controls,  # noqa: F401
    _one,
    _resolve,
    _store,
)
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import Settings
from tradepartner.discovery import note, note_cmd
from tradepartner.picks import journal, journal_cmd, journal_risk
from tradepartner.picks.commands import picks_dir
from tradepartner.picks.rules import PicksConfig, parse_pick_file

BOOK = "slow"
CFG = journal_risk.JournalConfig()


def _d(i: int) -> date:
    return date(2026, 1, 1) + timedelta(days=i)


def _elsewhere(s: Settings, name: str) -> Settings:
    folder = Path(s.store.path).parent / Path(name).stem
    folder.mkdir(exist_ok=True)
    path = str(folder / name)
    return Settings(_env_file=None, store={"path": path})


def _dir(s: Settings) -> Path:
    return picks_dir(s, PicksConfig().select(BOOK))


# ---- config -----------------------------------------------------------------------------


def test_journal_config_is_validated_at_load(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("JOURNAL_MIN_OBS", "90")
    with pytest.raises(ValueError, match="MIN_OBS"):
        journal_risk.JournalConfig()
    monkeypatch.setenv("JOURNAL_MIN_OBS", "20")
    monkeypatch.setenv("JOURNAL_EWMA_LAMBDA", "1.5")
    with pytest.raises(ValueError):
        journal_risk.JournalConfig()


# ---- risk (pure) ------------------------------------------------------------------------


def test_daily_returns_are_split_adjusted() -> None:
    closes = {_d(0): 100.0, _d(1): 50.0, _d(2): 51.0}
    r = journal_risk.daily_returns(closes, {_d(1): 2.0})
    assert r[_d(1)] == pytest.approx(0.0) and r[_d(2)] == pytest.approx(0.02)
    assert journal_risk.daily_returns(closes, {_d(1): 0.0})[_d(1)] == pytest.approx(-0.5)


def test_ewma_vol_weights_the_newest_return_most() -> None:
    assert journal_risk.ewma_vol([0.01, 0.01, 0.01], 0.9) == pytest.approx(0.01)
    old_big = journal_risk.ewma_vol([0.10, 0.0, 0.0, 0.0], 0.5)
    new_big = journal_risk.ewma_vol([0.0, 0.0, 0.0, 0.10], 0.5)
    assert new_big > old_big
    assert new_big == pytest.approx(math.sqrt(0.01 / (1 + 0.5 + 0.25 + 0.125)))


def _series(pattern: list[float], n: int = 40) -> dict[date, float]:
    return {_d(i): pattern[i % len(pattern)] for i in range(n)}


def test_risk_split_zero_and_sample_correlation() -> None:
    a = _series([0.01, -0.01, 0.02, -0.02])
    b = {d: -r for d, r in a.items()}  # perfectly hedged against a
    c = _series([0.03, 0.0, -0.03, 0.0, 0.01])  # unrelated and louder
    risk = journal_risk.book_risk({"A": 0.5, "B": 0.5, "C": 0.5}, {"A": a, "B": b, "C": c}, CFG)
    by = {n.symbol: n for n in risk.names}
    assert sum(n.risk_zero_corr or 0 for n in risk.names) == pytest.approx(1.0)
    assert sum(n.risk_sample_corr or 0 for n in risk.names) == pytest.approx(1.0)
    assert by["C"].vol and by["A"].vol and by["C"].vol > by["A"].vol
    assert by["C"].risk_zero_corr and by["C"].risk_zero_corr > by["C"].equal_share  # type: ignore[operator]
    # A and B cancel with correlations; with zero correlation they add
    assert risk.book_vol_sample_corr is not None and risk.book_vol_zero_corr is not None
    assert risk.book_vol_sample_corr < risk.book_vol_zero_corr
    assert by["A"].weight_share == pytest.approx(1 / 3)


def test_a_name_with_thin_history_is_skipped_and_named() -> None:
    a = _series([0.01, -0.01, 0.02])
    risk = journal_risk.book_risk({"A": 1.0, "THIN": 1.0}, {"A": a, "THIN": {_d(0): 0.01}}, CFG)
    assert [n.symbol for n in risk.names] == ["A"] and "THIN" in risk.skipped
    assert journal_risk.book_risk({"X": 1.0}, {}, CFG).names == ()


def test_few_common_sessions_leave_the_sample_version_empty() -> None:
    a = _series([0.01, -0.01, 0.02], 40)
    b = {_d(i): 0.01 * ((i % 3) - 1) for i in range(30, 70)}
    risk = journal_risk.book_risk({"A": 1.0, "B": 1.0}, {"A": a, "B": b}, CFG)
    assert risk.common_obs < CFG.min_obs
    assert all(n.risk_sample_corr is None for n in risk.names)
    assert all(n.risk_zero_corr is not None for n in risk.names)


# ---- risk at list time (store edge): no look-ahead, real path ---------------------------


def _wavy_store(s: Settings, tickers: list[str], late_junk: bool = False) -> None:
    """Bars with real movement for sessions up to the list date, known at each close."""
    from tradepartner.store.schema import init_schema

    sessions = [date(2026, 8, 3) + timedelta(days=i) for i in range(125)]
    sessions = [d for d in sessions if d.weekday() < 5 and d <= FRI]
    with duckdb.connect(s.store.path) as conn:
        init_schema(conn)
        for k, t in enumerate(tickers, 1):
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, "
                "'x', 'snapshot')",
                [t, t, datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 1, tzinfo=UTC)],
            )
            px = 50.0
            for i, d in enumerate(sessions):
                px *= 1 + 0.01 * k * (1 if (i * k) % 3 else -1)
                at = datetime(d.year, d.month, d.day, 21, 30, tzinfo=UTC)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1000000, ?, ?, 'x', 'bar')",
                    [t, d, px, px, px, px, at, at],
                )
            if late_junk:  # a bar for the list date restated after the run, and one after it
                later = NOW + timedelta(hours=3)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, 1, 1, 1, 1, 1000000, ?, ?, 'x', 'bar')",
                    [t, FRI, later, later],
                )
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, 9, 9, 9, 9, 1000000, ?, ?, 'x', 'bar')",
                    [t, FRI + timedelta(days=3), NOW, NOW],
                )


def _risk_row(s: Settings) -> dict[str, object]:
    (row,) = [r for r in journal.rows(_dir(s)) if r["row"] == journal_risk.RISK]
    return row


def test_risk_at_list_uses_only_bars_known_by_the_run_and_sessions_to_the_list_date(
    settings: Settings,
) -> None:
    _wavy_store(settings, ["AAA", "BBB"])
    picks = parse_pick_file(listing("AAA,0.05,x", "BBB,0.05,y"))
    cfg = PicksConfig().select(BOOK)
    assert journal_cmd.note_list_risk(settings, cfg, picks, NOW)
    clean = _risk_row(settings)
    assert clean["list_date"] == "2026-12-04" and len(clean["names"]) == 2  # type: ignore[arg-type]
    assert not journal_cmd.note_list_risk(settings, cfg, picks, NOW)  # keyed: no second row
    # now the same store with a restated list-date bar known later and a bar after the date
    other = _elsewhere(settings, "b.duckdb")
    _wavy_store(other, ["AAA", "BBB"], late_junk=True)
    assert journal_cmd.note_list_risk(other, cfg, picks, NOW)
    assert _risk_row(other)["names"] == clean["names"]


def test_risk_at_list_skips_a_name_with_no_history_and_never_raises(settings: Settings) -> None:
    _wavy_store(settings, ["AAA"])
    picks = parse_pick_file(listing("AAA,0.05,x", "ZZZ,0.05,y"))
    cfg = PicksConfig().select(BOOK)
    assert journal_cmd.note_list_risk(settings, cfg, picks, NOW)
    row = _risk_row(settings)
    assert "ZZZ" in row["skipped"] and [n["symbol"] for n in row["names"]] == ["AAA"]  # type: ignore[attr-defined,index]
    gone = _elsewhere(settings, "no.duckdb")
    assert journal_cmd.note_list_risk(gone, cfg, picks, NOW) is False


def test_a_real_run_records_the_risk_once(settings: Settings, tmp_path: Path) -> None:
    _wavy_store(settings, ["AAA"])
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=lambda s, c, b: broker)
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    for _ in range(2):
        r = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])
        assert r.exit_code == 0, r.output
    assert _risk_row(settings)["names"][0]["symbol"] == "AAA"  # type: ignore[index]


# ---- trade path (pure) ------------------------------------------------------------------


def test_trade_path_long_short_sessions_and_vol() -> None:
    days = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    closes = {days[0]: 48.0, days[1]: 55.0, days[2]: 60.0}
    p = journal_risk.trade_path(50.0, days, closes, None, "long")
    assert p is not None
    assert (p.mae, p.mae_session) == (pytest.approx(-0.04), days[0])
    assert (p.mfe, p.mfe_session) == (pytest.approx(0.20), days[2])
    assert p.realized_vol is not None and p.n_closes == 3
    s = journal_risk.trade_path(50.0, days, closes, None, "short")
    assert s is not None and s.mae == pytest.approx(-0.20) and s.mae_session == days[2]
    assert s.mfe == pytest.approx(0.04) and s.mfe_session == days[0]


def test_trade_path_split_missing_closes_and_bad_entry() -> None:
    days = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    split = journal_risk.trade_path(
        100.0, days, {days[0]: 100.0, days[1]: 50.0, days[2]: 52.0}, {days[1]: 2.0}, "long"
    )
    assert split is not None and split.mfe == pytest.approx(0.04) and split.mae == 0.0
    assert journal_risk.trade_path(0.0, days, {days[0]: 1.0}, None, "long") is None
    assert journal_risk.trade_path(50.0, days, {}, None, "long") is None
    one = journal_risk.trade_path(50.0, days, {days[2]: 51.0}, None, "long")
    assert one is not None and one.realized_vol is None and one.n_closes == 1


# ---- trade path at resolution (real path) -----------------------------------------------


def test_resolution_writes_one_path_row_per_resolved_prediction(
    settings: Settings, tmp_path: Path
) -> None:
    _store(settings, SECTOR, {"AAA": {**UP, **BIG}})
    _one(tmp_path, settings)
    _resolve(settings, tmp_path)
    (row,) = [r for r in journal.rows(_dir(settings)) if r["row"] == journal_risk.PATH]
    assert row["ticker"] == "AAA" and row["direction"] == "long"
    assert row["mae"] == 0.0 and row["mae_session"] == "2026-12-07"
    assert row["mfe"] == pytest.approx(0.2) and row["mfe_session"] == "2026-12-09"
    assert row["n_closes"] == 3 and "no intraday" in str(row["basis"]) and row["traded"] is False
    _resolve(settings, tmp_path)  # a rerun resolves nothing new and writes no second row
    assert len([r for r in journal.rows(_dir(settings)) if r["row"] == journal_risk.PATH]) == 1


def test_a_path_uses_only_bars_up_to_the_exit_session(settings: Settings, tmp_path: Path) -> None:
    _store(settings, SECTOR, {"AAA": {**UP, **BIG}})  # BIG: 500 after the window
    _one(tmp_path, settings)
    _resolve(settings, tmp_path)
    (row,) = [r for r in journal.rows(_dir(settings)) if r["row"] == journal_risk.PATH]
    assert row["mfe"] == pytest.approx(0.2) and row["exit_session"] == "2026-12-09"


# ---- return on invested capital ---------------------------------------------------------


def _snap(day: date, equity: float | None, shares: float, mark: float | None) -> dict[str, object]:
    return {
        "row": "snapshot",
        "session": day.isoformat(),
        "equity": equity,
        "positions": [{"symbol": "A", "shares": shares, "mark": mark}] if shares else [],
    }


def test_invested_return_beside_spy_on_the_same_capital() -> None:
    d = [date(2026, 12, 1) + timedelta(days=i) for i in range(4)]
    snaps = [
        _snap(d[0], 10_000.0, 100, 50.0),  # gross 5000
        _snap(d[1], 10_100.0, 100, 51.0),  # +100 on 5000 gross; gross now 5100
        _snap(d[2], 10_100.0, 0, None),  # flat: +0, opened 5100
        _snap(d[3], 10_100.0, 0, None),  # flat interval: gross 0
    ]
    spy = {d[0]: 400.0, d[1]: 404.0, d[2]: 402.0, d[3]: 402.0}
    r = journal_risk.invested_return(snaps, spy)
    assert r is not None and r.intervals == 2  # the flat-to-flat interval has no capital
    assert r.pnl == pytest.approx(100.0)
    assert r.avg_gross == pytest.approx(5100.0)  # the larger of each interval's two ends
    assert r.book_return == pytest.approx(100.0 / r.avg_gross)
    assert r.spy_pnl == pytest.approx(5100 * 0.01 + 5100 * (402 / 404 - 1))
    assert r.spy_return == pytest.approx(r.spy_pnl / r.avg_gross)
    assert (r.first, r.last) == (d[0], d[2])


def test_invested_return_skips_unusable_snapshots_and_missing_spy() -> None:
    d = [date(2026, 12, 1) + timedelta(days=i) for i in range(3)]
    snaps = [
        _snap(d[0], 10_000.0, 10, 50.0),
        _snap(d[1], None, 10, 50.0),
        _snap(d[2], 9_900.0, 10, None),
    ]
    assert journal_risk.invested_return(snaps, {d[0]: 1.0, d[1]: 1.0, d[2]: 1.0}) is None
    assert journal_risk.invested_return([_snap(d[0], 1.0, 1, 1.0)], {}) is None
    two = [_snap(d[0], 10_000.0, 10, 50.0), _snap(d[2], 10_050.0, 10, 55.0)]
    assert journal_risk.invested_return(two, {d[0]: 1.0}) is None  # no SPY close on the end


# ---- weekly note ------------------------------------------------------------------------


def _row(kind: str, **kw: object) -> dict[str, object]:
    return {"row": kind, "book": BOOK, "known_at": "2026-12-03T22:00:00+00:00", **kw}


def test_read_management_counts_interventions_and_medians() -> None:
    now = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    rows = [
        _row("intervention", code="skeptic_cut"),
        _row("intervention", code="skeptic_cut", known_at="2026-11-01T00:00:00+00:00"),
        _row("intervention", code="refused_list"),
        _row(
            "trade_path",
            asof="2026-11-13",
            mae=-0.02,
            mfe=0.05,
            realized_daily_vol=0.01,
            traded=True,
        ),
        _row(
            "trade_path",
            asof="2026-11-13",
            mae=-0.04,
            mfe=0.01,
            realized_daily_vol=0.03,
            traded=True,
        ),
        _row(
            "trade_path",
            asof="2026-11-13",
            mae=-0.50,
            mfe=0.50,
            realized_daily_vol=0.3,
            traded=False,
        ),  # a control
        _row(
            "risk_at_list",
            list_date="2026-12-04",
            names=[
                {
                    "symbol": "A",
                    "weight_share": 0.5,
                    "risk_sample_corr": 0.8,
                    "risk_zero_corr": 0.7,
                },
                {
                    "symbol": "B",
                    "weight_share": 0.5,
                    "risk_sample_corr": 0.2,
                    "risk_zero_corr": 0.3,
                },
            ],
        ),
    ]
    m = note_cmd.read_management(rows, BOOK, now, note.NoteConfig())
    assert m.interventions == (("refused_list", 1, 1), ("skeptic_cut", 1, 2))
    assert (m.paths, m.path_dates) == (2, 1)
    assert m.median_mae == pytest.approx(-0.03) and m.median_vol == pytest.approx(0.02)
    assert m.risk is not None and m.risk.top_risk == ("A", 0.8)
    assert m.risk.basis == "sample correlations"
    assert m.risk.eff_names_weight == pytest.approx(2.0)
    assert m.risk.eff_names_risk == pytest.approx(1 / (0.64 + 0.04))


def test_the_management_section_holds_back_medians_under_the_floor_and_labels_returns() -> None:
    cfg = note.NoteConfig()
    now = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    few = note.ManagementView(BOOK, None, (("skeptic_cut", 1, 2),), 3, 2, -0.03, 0.04, 0.02)
    many = note.ManagementView(BOOK, None, (), 40, 12, -0.03, 0.04, 0.02)
    text = "\n".join(note.management_lines(note.NoteData(now, now.date(), management=(few,)), cfg))
    assert "held back (n=3" in text and "skeptic_cut 1/2" in text and "Daily bars only" in text
    text = "\n".join(note.management_lines(note.NoteData(now, now.date(), management=(many,)), cfg))
    assert "median worst close -3.0%" in text and "Interventions: none recorded" in text
    full = note.render(
        note.NoteData(
            now,
            now.date(),
            books=(note.BookLine("slow", "slow: +1.0% vs SPY +2.0%", "dd", "open", "ROI LINE"),),
        ),
        cfg,
    )
    assert "Account return as scored (lists simulated at the open" in full
    assert "slow: +1.0% vs SPY +2.0%" in full and "ROI LINE" in full
    assert "## Management" in full and "No management journal could be read" in full


def test_invested_line_names_both_returns_and_the_basis() -> None:
    r = journal_risk.InvestedReturn(
        date(2026, 11, 2), date(2026, 12, 4), 20, 150.0, 5000.0, 0.03, 120.0, 0.024
    )
    line = note.invested_line(r)
    assert "book +3.00%" in line and "SPY on the same capital +2.40%" in line
    assert "difference +0.60%" in line and "Price return" in line


def test_the_note_edge_reads_the_journal_as_known_at_the_run_time(settings: Settings) -> None:
    d = _dir(settings)
    now = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
    journal.note(d, BOOK, journal.SKEPTIC_CUT, now - timedelta(days=1), key="a", symbol="A")
    journal.note(d, BOOK, journal.SKEPTIC_CUT, now + timedelta(days=1), key="b", symbol="B")
    rows = note_cmd.read_journal(d, now)
    assert len(rows) == 1
    assert note_cmd.read_invested(rows, settings.store.path, now) is None


def test_the_invested_return_reads_spy_from_the_store_as_known_at_the_run(
    settings: Settings,
) -> None:
    _wavy_store(settings, ["SPY"])
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        spy = dict(conn.execute("select session, close from prices_daily order by 1").fetchall())
    days = sorted(spy)[-3:]
    d = _dir(settings)
    for i, day in enumerate(days):
        body = _snap(day, 10_000.0 + 50 * i, 100, 50.0)
        body["known_at"] = datetime(day.year, day.month, day.day, 23, 0, tzinfo=UTC).isoformat()
        assert journal.append_row(d, {**body, "book": BOOK}, f"snapshot:{BOOK}:{day}")
    run = NOW + timedelta(days=1)
    rows = note_cmd.read_journal(d, run)
    got = note_cmd.read_invested(rows, settings.store.path, run)
    assert got is not None and got.intervals == 2 and got.pnl == pytest.approx(100.0)
    assert got.spy_pnl == pytest.approx(
        5000 * (spy[days[1]] / spy[days[0]] - 1) + 5000 * (spy[days[2]] / spy[days[1]] - 1)
    )


def test_a_tampered_journal_and_a_bad_config_never_change_orders_or_resolution(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Run level: the journal is records only. A damaged journal file and an invalid
    JOURNAL_* value leave `picks run` sending the same order and `picks resolve` writing the
    same resolution rows."""
    _wavy_store(settings, ["AAA"])
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))

    def run(book: str) -> tuple[int, list[str]]:
        broker = FakeBroker(
            clock=lambda: NOW, price_of=lambda s: 50.0, auto_fill=False,
            assets=FakeBroker.active_assets("AAA"), paper=True,
        )  # fmt: skip
        app = cli.make_app(
            settings=lambda: settings, clock=lambda: NOW, broker=lambda s, c, b: broker
        )
        r = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])
        return r.exit_code, sorted(o.client_order_id for o in broker.open_orders())

    clean = run(BOOK)
    assert clean[0] == 0 and clean[1]
    # a second book directory is not available here, so repeat on a fresh store folder
    other = _elsewhere(settings, "tampered.duckdb")
    _wavy_store(other, ["AAA"])
    journal.journal_path(_dir(other)).parent.mkdir(parents=True, exist_ok=True)
    journal.journal_path(_dir(other)).write_text('"junk"\n[1]\n{not json\n')
    monkeypatch.setenv("JOURNAL_MIN_OBS", "9999")
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, auto_fill=False,
        assets=FakeBroker.active_assets("AAA"), paper=True,
    )  # fmt: skip
    app = cli.make_app(settings=lambda: other, clock=lambda: NOW, broker=lambda s, c, b: broker)
    r = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])
    assert r.exit_code == 0, r.output
    assert sorted(o.client_order_id for o in broker.open_orders()) == clean[1]


def test_resolution_rows_land_with_a_tampered_journal(settings: Settings, tmp_path: Path) -> None:
    _store(settings, SECTOR, {"AAA": {**UP, **BIG}})
    _one(tmp_path, settings)
    journal.journal_path(_dir(settings)).write_text("[1]\n")
    _resolve(settings, tmp_path)  # asserts exit 0 and reads the resolution chain
    from tradepartner.picks import ledger as lg

    rows = lg.resolutions(_dir(settings))
    assert [r["status"] for r in rows] == ["resolved"]


def test_non_finite_closes_and_ratios_never_reach_the_rows() -> None:
    nan = float("nan")
    days = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)]
    p = journal_risk.trade_path(
        50.0, days, {days[0]: nan, days[1]: 55.0, days[2]: 60.0}, None, "long"
    )
    assert p is not None and p.n_closes == 2 and math.isfinite(p.mae) and math.isfinite(p.mfe)
    assert journal_risk.trade_path(nan, days, {days[1]: 55.0}, None, "long") is None
    assert journal_risk.trade_path(50.0, days, {d: nan for d in days}, None, "long") is None
    inf = float("inf")
    assert journal_risk.daily_returns({days[0]: 1.0, days[1]: inf}) == {}
    assert journal_risk.daily_returns({days[0]: 1.0, days[1]: nan}) == {}
    assert journal_risk.daily_returns({days[0]: 10.0, days[1]: 5.0}, {days[1]: nan}) == {
        days[1]: pytest.approx(-0.5)
    }


BROKERS: list[FakeBroker] = []


def _real_run(settings: Settings, tmp_path: Path) -> tuple[int, str, list[str]]:
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, auto_fill=False,
        assets=FakeBroker.active_assets("AAA"), paper=True,
    )  # fmt: skip
    BROKERS[:] = [broker]
    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=lambda s, c, b: broker)
    r = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])
    return r.exit_code, r.output, sorted(o.client_order_id for o in broker.open_orders())


def test_the_risk_row_is_written_after_the_orders_and_a_failure_never_stops_them(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wavy_store(settings, ["AAA"])
    calls: list[int] = []
    real = journal_cmd.note_list_risk

    def spy(*a: object, **k: object) -> bool:
        calls.append(len(BROKERS[0].open_orders()))  # orders already at the broker
        return real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(journal_cmd, "note_list_risk", spy)
    code, _, orders = _real_run(settings, tmp_path)
    assert code == 0 and orders and _risk_row(settings)
    assert calls == [len(orders)]  # the risk step ran after the orders were sent


def test_a_failing_risk_step_or_a_failed_import_still_sends_the_orders(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import sys

    _wavy_store(settings, ["AAA"])
    clean = _real_run(settings, tmp_path)
    assert clean[0] == 0 and clean[2]
    for how in ("raise", "import"):
        other = _elsewhere(settings, f"{how}.duckdb")
        _wavy_store(other, ["AAA"])
        if how == "raise":

            def boom(*a: object, **k: object) -> bool:
                raise RuntimeError("risk step failed")

            monkeypatch.setattr(journal_cmd, "note_list_risk", boom)
        else:
            monkeypatch.undo()
            monkeypatch.setitem(sys.modules, "tradepartner.picks.journal_cmd", None)
        code, out, orders = _real_run(other, tmp_path)
        assert code == 0, out
        assert orders == clean[2]
        assert "journal risk row was not recorded" in out
        assert not [r for r in journal.rows(_dir(other)) if r["row"] == journal_risk.RISK]


def test_a_bad_journal_config_prints_one_warning_and_the_run_goes_on(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _wavy_store(settings, ["AAA"])
    monkeypatch.setenv("JOURNAL_MIN_OBS", "9999")
    code, out, orders = _real_run(settings, tmp_path)
    assert code == 0 and orders
    assert out.count("journal risk row was not recorded") == 1 and "JOURNAL_MIN_OBS" in out


def test_a_failing_send_raises_its_own_error_and_still_records_the_risk(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks import commands

    _wavy_store(settings, ["AAA"])

    def refuse(*a: object, **k: object) -> list[str]:
        raise commands.Refused("refused: send exploded")

    monkeypatch.setattr(commands, "send_orders", refuse)
    code, out, orders = _real_run(settings, tmp_path)
    assert code != 0 and "send exploded" in out and orders == []
    assert _risk_row(settings)["list_date"] == "2026-12-04"  # the stored list keeps its risk


def test_nan_equity_or_marks_make_a_snapshot_unusable() -> None:
    d = [date(2026, 12, 1) + timedelta(days=i) for i in range(3)]
    nan = float("nan")
    snaps = [_snap(d[0], 10_000.0, 10, 50.0), _snap(d[1], nan, 10, 50.0), _snap(d[2], 1.0, 10, nan)]
    assert journal_risk.invested_return(snaps, {x: 1.0 for x in d}) is None
