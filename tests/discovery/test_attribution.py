"""Attribution of resolved predictions (#3784 component G): parts that sum, the n >= 30
floor, forecast kept apart from decision, and nothing read that was not known by the read time."""

from __future__ import annotations

import dataclasses
from datetime import UTC, date, datetime, timedelta
from functools import partial
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.adapters.broker import OrderRequest, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import Settings
from tradepartner.discovery import attribution as at
from tradepartner.discovery import attribution_cmd
from tradepartner.discovery.attribution_cmd import read_rows
from tradepartner.picks import ledger as lg
from tradepartner.picks import reconcile
from tradepartner.picks.rules import PicksConfig
from tradepartner.store.schema import init_schema

NOW = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)  # Friday after the close
LATER = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
ASOF = date(2026, 12, 4)
E, D2, D3 = date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9)
DAYS = [d for d in (date(2026, 11, 6) + timedelta(days=i) for i in range(50)) if d.weekday() < 5]
TICKERS = {"AAA": 3571, "BBB": 3572, "CCC": 3573, "DDD": 3574, "SPY": None}
COST = 1 / 1.001  # the entry haircut every level carries


def _pred(**kw: object) -> lg.Prediction:
    base = {
        "run_id": "r", "book": "slow", "asof": ASOF, "known_at": NOW, "security_id": "AAA",
        "ticker": "AAA", "source": "analyst", "screen": "mom", "screen_version": "v1",
        "direction": "long", "horizon": 3, "comparison": "SPY", "probability": 0.7,
        "reason": "x", "sell_condition": "", "model": "m", "prompt_version": "p",
    }  # fmt: skip
    return lg.Prediction(**{**base, **kw})  # type: ignore[arg-type]


def _store(settings: Settings, prices: dict[str, dict[date, tuple[float, float]]]) -> None:
    with duckdb.connect(settings.store.path) as conn:
        init_schema(conn)
        t0 = datetime(2020, 1, 1, tzinfo=UTC)
        for t, sic in TICKERS.items():
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, "
                "'x', 'snapshot')",
                [t, t, t0, t0],
            )
            if sic is not None:
                conn.execute(
                    "INSERT INTO classifications (security_id, sic, security_type, rule, "
                    "known_at, ingested_at, source, provenance) VALUES (?, ?, 'common', 'r', ?, "
                    "?, 'x', 'snapshot')",
                    [t, sic, t0, t0],
                )
            for d in DAYS:
                o, c = prices.get(t, {}).get(d, (50.0, 50.0))
                at_ = datetime(d.year, d.month, d.day, 21, 30, tzinfo=UTC)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, ?, ?, ?, ?, 1000000, ?, ?, 'x', 'bar')",
                    [t, d, o, max(o, c), min(o, c), c, at_, at_],
                )


def _app(settings: Settings, now: datetime):  # type: ignore[no-untyped-def]
    return cli.make_app(settings=lambda: settings, clock=lambda: now)


def _book(tmp_path: Path, preds: list[lg.Prediction]) -> None:
    lg.append_chain(tmp_path / "data" / "picks" / lg.PREDICTIONS, [p.body() for p in preds])


def _resolve(settings: Settings) -> None:
    r = CliRunner().invoke(_app(settings, LATER), ["picks", "resolve"])
    assert r.exit_code == 0, r.output


def _attribute(settings: Settings, now: datetime, monkeypatch: pytest.MonkeyPatch) -> str:
    monkeypatch.setenv("ATTRIBUTION_MIN_GROUP_N", "1")
    r = CliRunner().invoke(_app(settings, now), ["discovery", "attribution"])
    assert r.exit_code == 0, r.output
    return r.output


@pytest.fixture(autouse=True)
def _no_controls(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("LEDGER_CONTROL_N", "0")


# ---- pure ------------------------------------------------------------------------------


def test_parts_sum_to_the_total_and_a_short_flips_every_sign() -> None:
    long = at.attribute_one(_pred(), 0.10, 0.02, 0.05, 0.04)
    assert [s.label for s in long.steps] == [
        "market", "sector vs market", "screen vs sector", "pick vs screen",
    ]  # fmt: skip
    assert sum(s.value for s in long.steps) == pytest.approx(long.total) == pytest.approx(0.10)
    short = at.attribute_one(_pred(direction="short"), 0.10, 0.02, 0.05, 0.04)
    assert short.total == pytest.approx(-0.10)
    assert [s.value for s in short.steps] == pytest.approx([-s.value for s in long.steps])


def test_a_missing_level_is_skipped_and_the_step_spans_it_by_name() -> None:
    no_screen = at.attribute_one(_pred(screen=""), 0.10, 0.02, 0.05, None)
    assert [s.label for s in no_screen.steps] == ["market", "sector vs market", "pick vs sector"]
    assert sum(s.value for s in no_screen.steps) == pytest.approx(0.10)
    bare = at.attribute_one(_pred(), 0.10, 0.02, None, None)
    assert [s.label for s in bare.steps] == ["market", "pick vs market"]
    assert sum(s.value for s in bare.steps) == pytest.approx(0.10)


def test_a_group_prints_only_at_the_floor() -> None:
    cfg = at.AttributionConfig()
    assert cfg.min_group_n == 30
    row = at.attribute_one(_pred(), 0.01, 0.0, 0.0, None)
    few, held = at.attribute([row] * 29, cfg)
    assert few == [] and held["all"] == 1
    enough, _ = at.attribute([row] * 30, cfg)
    assert {g.tag for g in enough} >= {"all", "source", "horizon"}
    assert (
        at.attribute([row] * 29 + [at.attribute_one(_pred(source="human"), 0.0, 0, 0, 0)], cfg)[0][
            0
        ].n
        == 30
    )  # 29 + 1 reaches the floor overall, but `human` alone (n=1) is held back


def test_probability_tag_is_a_band_and_hotspots_leave_the_market_out() -> None:
    assert at.probability_bucket(None, (0.5, 0.7)) == "none"
    assert at.probability_bucket(0.6, (0.5, 0.7)) == "0.5-0.7"
    assert at.probability_bucket(0.9, (0.5, 0.7)) == "0.7-1"
    cfg = at.AttributionConfig(min_group_n=4)
    rows = [
        at.attribute_one(_pred(asof=ASOF - timedelta(days=30 * i)), 0.1 + i * 1e-3, 0.5, 0.0, 0.0)
        for i in range(8)
    ]
    groups, _ = at.attribute(rows, cfg)
    spots = at.hotspots(groups, cfg)
    assert spots and all(h.part != at.MARKET for h in spots)


# ---- the store edge ---------------------------------------------------------------------


def test_an_all_market_loss_attributes_to_the_market(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    down = {E: (50.0, 50.0), D2: (50.0, 45.0), D3: (45.0, 45.0)}
    _store(settings, {t: down for t in TICKERS})
    _book(
        tmp_path,
        [_pred(ticker=t, security_id=t, source=s) for t, s in
         [("AAA", "analyst"), ("BBB", "screen"), ("CCC", "screen")]],
    )  # fmt: skip
    _resolve(settings)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        rows, left = read_rows(
            conn, tmp_path / "data" / "picks", PicksConfig().select("slow"),
            at.AttributionConfig(), LATER,
        )  # fmt: skip
    assert left["unresolved"] == 0 and len(rows) == 3
    loss = 0.9 * COST - 1
    for r in rows:
        steps = {s.label: s.value for s in r.steps}
        assert r.total == pytest.approx(loss)
        assert sum(steps.values()) == pytest.approx(r.total)
        assert steps["market"] == pytest.approx(loss)
        assert all(abs(v) < 1e-9 for k, v in steps.items() if k != "market")
    out = _attribute(settings, LATER, monkeypatch)
    assert "falsifier fired: n/a" in out
    assert "decision quality" in out and "forecast quality" in out
    assert "screen vs sector" in out  # the three names share a screen on the same list


def test_the_attribution_read_is_utc_under_a_new_york_shell(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """#4159: `discovery attribution` opens the store itself. A New York-time shell must not
    change which bars are known by the read time: the connection is pinned to UTC."""
    import time

    down = {E: (50.0, 50.0), D2: (50.0, 45.0), D3: (45.0, 45.0)}
    _store(settings, {t: down for t in TICKERS})
    _book(tmp_path, [_pred()])
    _resolve(settings)
    seen: list[datetime] = []
    real = attribution_cmd.load_series

    def spy(conn: duckdb.DuckDBPyConnection, *args: object, **kwargs: object) -> object:
        seen.append(conn.execute("SELECT max(known_at) FROM prices_daily").fetchone()[0])  # type: ignore[index]
        return real(conn, *args, **kwargs)  # type: ignore[arg-type]

    monkeypatch.setattr(attribution_cmd, "load_series", spy)
    monkeypatch.setenv("TZ", "America/New_York")
    time.tzset()
    try:
        out = _attribute(settings, LATER, monkeypatch)
    finally:
        monkeypatch.undo()
        time.tzset()
    assert seen and all(v.utcoffset() == timedelta(0) for v in seen), seen
    assert "1 attributed" in out


def test_nothing_resolved_after_the_read_time_is_read(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store(settings, {})
    _book(tmp_path, [_pred()])
    _resolve(settings)  # the resolution row is stamped LATER (2026-12-12)
    before = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)  # the horizon had ended, the row had not
    out = _attribute(settings, before, monkeypatch)
    assert "0 attributed" in out and "1 not resolved by now" in out
    assert "attributed" in _attribute(settings, LATER, monkeypatch)
    assert "1 attributed" in _attribute(settings, LATER, monkeypatch)


def _picks_fill(tmp_path: Path, price: float, at: datetime) -> Path:
    """A picks-style book: the order is logged in sent.jsonl, filled at the broker, and the
    fill reaches the book's own records through `reconcile` (no journal tables involved)."""
    directory = tmp_path / "data" / "picks"
    req = OrderRequest("o1", "AAA", Side.BUY, notional=1000.0)
    reconcile.note_sent(directory, "slow", req, NOW)
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: price, paper=True,
        assets=FakeBroker.active_assets("AAA"),
    )  # fmt: skip
    broker.submit(req)
    reconcile.reconcile(broker, directory, "slow", at, 0.01)
    return directory


def test_a_picks_book_fill_reaches_attribution_through_its_own_records(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    up = {E: (50.0, 50.0), D2: (50.0, 55.0), D3: (55.0, 60.0)}
    _store(settings, {"AAA": up})
    _book(tmp_path, [_pred(traded=True, order_ids=("o1",))])
    directory = _picks_fill(tmp_path, 51.0, NOW + timedelta(days=3))
    # a fill the book only learned of after the read time (a later reconcile) must not count
    reconcile._append(
        directory / reconcile.FILLS,
        {"book": "slow", "client_order_id": "o1", "symbol": "AAA", "side": "buy", "quantity": 10.0,
         "price": 99.0, "filled_at": LATER.isoformat(), "broker_fill_id": "late",
         "known_at": (LATER + timedelta(days=1)).isoformat()},
    )  # fmt: skip
    _resolve(settings)
    out = _attribute(settings, LATER, monkeypatch)
    # filled at 51 against a 50 open: -2% of the position given up; the 99 fill is unknown yet
    assert "fill vs next open, traded rows): -0.0200" in out
    assert "1: " in out and "20: " not in out  # only sessions closed by the read time


def test_reconcile_records_each_fill_once(tmp_path: Path) -> None:
    directory = _picks_fill(tmp_path, 51.0, NOW)
    first = (directory / reconcile.FILLS).read_text()
    broker = FakeBroker(clock=lambda: NOW, price_of=lambda s: 51.0, paper=True)
    reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=1), 0.01)
    assert (directory / reconcile.FILLS).read_text() == first  # a rerun adds nothing
    got = reconcile.recorded_fills(directory, "slow", NOW - timedelta(days=1))
    assert got == {}  # known_at is the reconcile time, after this read time
    got = reconcile.recorded_fills(directory, "slow", NOW)
    assert [(f.side, f.price) for f in got["o1"]] == [("buy", 51.0)]


def test_means_use_the_ledgers_overlap_correction_and_the_timing_window() -> None:
    days = [
        ASOF - timedelta(days=i) for i in range(0, 12) if (ASOF - timedelta(days=i)).weekday() < 5
    ]
    rows = [
        at.attribute_one(
            _pred(asof=d, ticker=f"T{i}", horizon=5), 0.01 * (1 + i % 3), 0.0, 0.0, 0.0,
            timing={20: 0.02 * (1 + i % 2)},
        )
        for i, d in enumerate(days)
    ]  # fmt: skip
    group = at.summarise("all", "all", rows)
    ledger = lg.stat([lg.Scored(r.pred, r.total) for r in rows])
    assert group.total.se == pytest.approx(ledger.se)
    long = lg.stat(
        [lg.Scored(dataclasses.replace(r.pred, horizon=20), r.timing[20] or 0.0) for r in rows]
    )
    assert group.timing[20].se == pytest.approx(long.se)  # clustered on the 20-session window


def test_a_non_positive_timing_session_is_refused_at_config_load(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    for bad in ((0, 5), (-1,), ()):
        with pytest.raises(ValueError, match="timing_sessions"):
            at.AttributionConfig(timing_sessions=bad)
    monkeypatch.setenv("ATTRIBUTION_TIMING_SESSIONS", "[0,5]")
    with pytest.raises(ValueError, match="timing_sessions"):
        at.AttributionConfig()


def test_a_part_below_the_floor_prints_n_a() -> None:
    from tradepartner.discovery.attribution_cmd import _m

    assert "n/a (only 2 rows" in _m(at.Mean(2, 0.01, 0.01), 30)
    assert _m(at.Mean(30, 0.01, 0.01), 30).startswith("+0.0100")


def test_a_torn_fills_file_is_refused_with_its_name_and_reconcile_still_completes(
    tmp_path: Path,
) -> None:
    directory = _picks_fill(tmp_path, 51.0, NOW)
    path = directory / reconcile.FILLS
    good = path.read_text()
    path.write_text(good + '{"book": "slow", "client_order_id": "o1", "sym')  # cut off mid-write
    req = OrderRequest("o2", "AAA", Side.BUY, notional=1000.0)
    reconcile.note_sent(directory, "slow", req, NOW)
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 52.0, paper=True,
        assets=FakeBroker.active_assets("AAA"),
    )  # fmt: skip
    broker.submit(OrderRequest("o1", "AAA", Side.BUY, notional=1000.0))
    broker.submit(req)
    breaks = reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=1), 0.01)
    assert isinstance(breaks, list)  # the book's own reconcile finished
    assert path.read_text() == good + '{"book": "slow", "client_order_id": "o1", "sym'  # untouched
    last = reconcile.last_result(directory, "slow")
    assert last is not None and "fills.jsonl" in str(last["fills_store"])
    assert "torn" in str(last["fills_store"])
    # the reader skips the cut-off line and still returns the intact row
    assert [f.price for f in reconcile.recorded_fills(directory, "slow", LATER)["o1"]] == [51.0]
    assert "fills.jsonl" in reconcile.fills_file_problem(directory, "slow")


def test_a_clean_reconcile_adds_no_fills_store_note(tmp_path: Path) -> None:
    directory = _picks_fill(tmp_path, 51.0, NOW)
    last = reconcile.last_result(directory, "slow")
    assert last is not None and "fills_store" not in last
    assert reconcile.fills_file_problem(directory, "slow") == ""


def test_note_fills_holds_a_lock_across_the_read_and_the_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    held: list[bool] = []
    real = fcntl.flock

    def spy(fd: int, op: int) -> None:
        held.append(op == fcntl.LOCK_EX)
        real(fd, op)

    monkeypatch.setattr(reconcile.fcntl, "flock", spy)
    _picks_fill(tmp_path, 51.0, NOW)
    assert True in held  # an exclusive lock was taken around the read-then-append


def _store_two_revisions(tmp_path: Path) -> tuple[Path, FakeBroker]:
    directory = tmp_path / "data" / "picks"
    req = OrderRequest("o1", "AAA", Side.BUY, notional=1000.0)
    reconcile.note_sent(directory, "slow", req, NOW)
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, paper=True,
        assets=FakeBroker.active_assets("AAA"),
    )  # fmt: skip
    broker.submit(req)
    reconcile.reconcile(broker, directory, "slow", NOW, 0.01)
    return directory, broker


def test_a_broker_fill_corrected_after_storage_is_a_new_revision_read_as_of_the_read_time(
    tmp_path: Path,
) -> None:
    directory, broker = _store_two_revisions(tmp_path)
    (first,) = broker._fills
    broker._fills[0] = dataclasses.replace(first, quantity=first.quantity - 3, price=50.5)
    again = NOW + timedelta(days=1)
    reconcile.reconcile(broker, directory, "slow", again, 0.01)
    reconcile.reconcile(broker, directory, "slow", again + timedelta(days=1), 0.01)  # unchanged
    assert len((directory / reconcile.FILLS).read_text().splitlines()) == 2  # old row kept
    before = reconcile.recorded_fills(directory, "slow", NOW + timedelta(hours=1))["o1"]
    after = reconcile.recorded_fills(directory, "slow", again)["o1"]
    assert [(f.quantity, f.price) for f in before] == [(first.quantity, first.price)]
    assert [(f.quantity, f.price) for f in after] == [(first.quantity - 3, 50.5)]  # replaces it


def test_a_correction_that_flips_back_is_stored_again(tmp_path: Path) -> None:
    directory, broker = _store_two_revisions(tmp_path)
    (first,) = broker._fills
    broker._fills[0] = dataclasses.replace(first, price=51.0)
    reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=1), 0.01)
    broker._fills[0] = first
    reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=2), 0.01)
    got = reconcile.recorded_fills(directory, "slow", NOW + timedelta(days=3))["o1"]
    assert [f.price for f in got] == [first.price]


def test_rerun_dedupes_against_the_same_fills_and_skips_other_orders_fills(
    tmp_path: Path,
) -> None:
    directory, broker = _store_two_revisions(tmp_path)
    other = OrderRequest("zz", "AAA", Side.BUY, notional=500.0)  # never logged by this book
    broker.submit(other)
    reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=1), 0.01)
    rows = (directory / reconcile.FILLS).read_text().splitlines()
    assert len(rows) == 1 and '"zz"' not in rows[0]


def test_a_torn_fills_store_is_an_attention_item_in_status_and_fails_the_nightly_step(
    tmp_path: Path,
) -> None:
    from tradepartner.discovery import nightly as nt

    s = Settings(_env_file=None, store={"path": str(tmp_path / "store.duckdb")})
    directory = tmp_path / "data" / "picks"
    cfg = PicksConfig().select("slow")
    assert directory == nt.picks_dir(s, cfg)
    reconcile.note_sent(directory, "slow", OrderRequest("o1", "AAA", Side.BUY, notional=1.0), NOW)
    (directory / reconcile.FILLS).write_text('{"book": "slow", "client_order_id": "o1", "sy')
    with pytest.raises(RuntimeError, match=r"fills\.jsonl is torn"):
        nt._guard_step(s, "slow")
    results = nt.nightly(
        s, lambda: NOW, lambda _: None, steps=[("guard slow", partial(nt._guard_step, s, "slow"))]
    )
    assert not results[0].ok
    healthy, line = nt.status_line(s, lambda: NOW)
    assert not healthy and line.startswith("discovery ATTENTION") and "torn" in line


def test_picks_reconcile_names_a_torn_fills_store(tmp_path: Path) -> None:
    from tradepartner.picks.guard_cmd import reconcile_book

    s = Settings(_env_file=None, store={"path": str(tmp_path / "store.duckdb")})
    directory, _ = _store_two_revisions(tmp_path)
    (directory / reconcile.FILLS).write_text('{"book": "slow", "cli')
    lines: list[str] = []
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda x: 50.0, paper=True,
        assets=FakeBroker.active_assets("AAA"),
    )  # fmt: skip
    broker.submit(OrderRequest("o1", "AAA", Side.BUY, notional=1000.0))
    reconcile_book(
        "slow", settings=lambda: s, clock=lambda: NOW + timedelta(days=1),
        broker=lambda *_a: broker, out=lines.append,
    )  # fmt: skip
    assert any("ATTENTION fills store" in ln and "torn" in ln for ln in lines)


def test_the_fills_lock_spans_the_read_through_the_append(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fcntl

    events: list[str] = []
    real_flock, real_rows, real_append = fcntl.flock, reconcile._fill_rows, reconcile._append

    def spy_flock(fd: int, op: int) -> None:
        events.append("lock" if op == fcntl.LOCK_EX else "unlock")
        real_flock(fd, op)

    def spy_rows(path: Path, book: str):  # type: ignore[no-untyped-def]
        events.append("read")
        return real_rows(path, book)

    def spy_append(path: Path, row: dict[str, object]) -> None:
        events.append("append")
        real_append(path, row)

    monkeypatch.setattr(reconcile.fcntl, "flock", spy_flock)
    monkeypatch.setattr(reconcile, "_fill_rows", spy_rows)
    monkeypatch.setattr(reconcile, "_append", spy_append)
    _store_two_revisions(tmp_path)
    fill_events = events[events.index("lock") :]
    assert fill_events.index("lock") < fill_events.index("read") < fill_events.index("append")
    assert fill_events.index("append") < fill_events.index("unlock")


def test_a_row_with_an_unparseable_value_is_torn_and_reconcile_still_completes(
    tmp_path: Path,
) -> None:
    directory, broker = _store_two_revisions(tmp_path)
    path = directory / reconcile.FILLS
    path.write_text(path.read_text().replace('"quantity": 20.0', '"quantity": "n/a"'))
    assert "torn" in reconcile.fills_file_problem(directory, "slow")
    reconcile.reconcile(broker, directory, "slow", NOW + timedelta(days=1), 0.01)  # no raise
    last = reconcile.last_result(directory, "slow")
    assert last is not None and "torn" in str(last["fills_store"])


def test_an_unreadable_fills_store_is_reported_after_the_reconcile_result(
    tmp_path: Path,
) -> None:
    from tradepartner.picks.guard_cmd import reconcile_book

    s = Settings(_env_file=None, store={"path": str(tmp_path / "store.duckdb")})
    directory, _ = _store_two_revisions(tmp_path)
    (directory / reconcile.FILLS).unlink()
    (directory / reconcile.FILLS).mkdir()  # exists but cannot be read as a file
    assert "cannot be read" in reconcile.fills_file_problem(directory, "slow")  # no raise
    lines: list[str] = []
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda x: 50.0, paper=True,
        assets=FakeBroker.active_assets("AAA"),
    )  # fmt: skip
    broker.submit(OrderRequest("o1", "AAA", Side.BUY, notional=1000.0))
    reconcile_book(
        "slow", settings=lambda: s, clock=lambda: NOW + timedelta(days=1),
        broker=lambda *_a: broker, out=lines.append,
    )  # fmt: skip
    assert "reconciled, no breaks" in lines[0]
    assert "ATTENTION fills store" in lines[1]


def test_breaks_print_before_the_fills_store_note(tmp_path: Path) -> None:
    from tradepartner.picks.guard_cmd import reconcile_book
    from tradepartner.picks.rules import Refused

    s = Settings(_env_file=None, store={"path": str(tmp_path / "store.duckdb")})
    directory, _ = _store_two_revisions(tmp_path)
    (directory / reconcile.FILLS).write_text('{"book": "slow", "cli')
    empty = FakeBroker(clock=lambda: NOW, price_of=lambda x: 50.0, paper=True)  # order unknown
    with pytest.raises(Refused) as err:
        reconcile_book(
            "slow", settings=lambda: s, clock=lambda: NOW + timedelta(days=1),
            broker=lambda *_a: empty, out=lambda _l: None,
        )  # fmt: skip
    lines = err.value.lines
    assert lines[0].startswith("BREAK") and "ATTENTION fills store" in lines[-1]
