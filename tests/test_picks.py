"""The pick book's rules, record and send path (spike, owner word 2026-12-02)."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from tradepartner.adapters.alpaca_trading_raw import AlpacaPaperCredentialsError
from tradepartner.adapters.broker import Asset, OrderRequest, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import RiskConfig, Settings
from tradepartner.picks import guard, reconcile, record
from tradepartner.picks.commands import send_orders as _send_orders
from tradepartner.picks.rules import (
    Facts,
    PickList,
    PicksConfig,
    account_guard,
    parse_pick_file,
    plan_orders,
    validate,
)
from tradepartner.picks.score import (
    Market,
    Rebalance,
    beta,
    draw_paths,
    max_drawdown,
    percentile,
    simulate,
)


def send_orders(b, orders, directory, now, book_id, **kw):  # type: ignore[no-untyped-def]
    """`commands.send_orders` as `run_picks` calls it: inside a started, unended run."""
    if not kw.get("dry_run"):
        guard.append(directory, kw.get("book") or book_id, "run_start", now, run_id="t")
    return _send_orders(b, orders, directory, now, book_id, **kw)


FRI, MON = date(2026, 12, 4), date(2026, 12, 7)
NOW = datetime(2026, 12, 4, 22, 0, tzinfo=UTC)
CFG, RISK = PicksConfig(), RiskConfig()
OK = Asset(tradable=True, fractionable=True, status="active", cusip=None)


def listing(*rows: str) -> str:
    return (
        "list_date: 2026-12-04\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n"
        + "\n".join(rows)
        + "\n"
    )


def good(close: float = 50.0, dv: float = 9e6, asset: Asset | None = OK) -> Facts:
    return Facts(asset, close, FRI, dv)


def check(text: str, facts: dict[str, Facts]) -> list[str]:
    return validate(parse_pick_file(text), facts, CFG, RISK, order_session=MON)


def test_good_list_passes() -> None:
    assert check(listing('AAA,0.05,"cheap, good"'), {"AAA": good()}) == []


@pytest.mark.parametrize(
    ("row", "fact", "word"),
    [
        ("AAA,0.05,x", good(close=5.0), "not above"),
        ("AAA,0.05,x", good(dv=1.0), "illiquid"),
        ("AAA,0.05,x", good(asset=None), "unknown"),
        ("AAA,0.05,x", good(asset=Asset(False, False, "active", None)), "not tradable"),
        ("AAA,-0.05,x", good(), "long only"),
        ("AAA,0.06,x", good(), "over cap"),
        ("AAA,0.05,", good(), "no reason"),
        ("AAA,0.05,x", Facts(OK, 50.0, date(2026, 12, 3), 9e6), "last close"),
    ],
)
def test_each_refusal(row: str, fact: Facts, word: str) -> None:
    assert any(word in p for p in check(listing(row), {"AAA": fact}))


def test_too_many_names_and_sum_over_one() -> None:
    names = [f"T{i:02d}" for i in range(21)]
    problems = check(listing(*(f"{n},0.05,x" for n in names)), {n: good() for n in names})
    assert any("max_names" in p for p in problems)
    assert any("weights sum" in p for p in problems)


def test_duplicate_and_bad_file() -> None:
    assert any(
        "more than once" in p for p in check(listing("AAA,0.05,x", "AAA,0.01,y"), {"AAA": good()})
    )
    with pytest.raises(ValueError):
        parse_pick_file("ticker,weight,reason\nAAA,0.05,x\n")
    with pytest.raises(ValueError, match="model"):
        parse_pick_file("list_date: 2026-12-04\nmodel:\nprompt_version: p\nticker,weight,reason\n")
    assert parse_pick_file(listing("AAA,0.05,x")).model == "m1"


def test_guard() -> None:
    assert account_guard(strategy_window_open=False, positions={}, opened_by_picks=[]) == []
    assert account_guard(strategy_window_open=True, positions={}, opened_by_picks=[])
    assert account_guard(
        strategy_window_open=False, positions={"ZZZ": 1.0}, opened_by_picks=["AAA"]
    )
    assert not account_guard(
        strategy_window_open=False, positions={"AAA": 1.0}, opened_by_picks=["AAA"]
    )


def test_plan_trims_exits_and_buys() -> None:
    picks = parse_pick_file(listing("AAA,0.05,x", "BBB,0.05,y"))
    orders = plan_orders(
        picks,
        {"AAA": 200.0, "OLD": 10.0},
        {"AAA": 50.0, "OLD": 10.0, "BBB": 20.0},
        100_000.0,
        50_000.0,
        RISK,
        CFG,
        9,
        MON,
    )
    got = {(o.request.symbol, o.request.side): o.request for o in orders}
    assert got[("OLD", Side.SELL)].quantity == 10.0
    assert got[("AAA", Side.SELL)].quantity == pytest.approx(100.0)  # 10000 held, 5000 target
    assert got[("BBB", Side.BUY)].notional == 5000.0
    assert [o.note for o in orders] == ["sell", "sell", "buy"]


def test_plan_refuses_overspend() -> None:
    picks = parse_pick_file(listing("AAA,0.05,x"))
    with pytest.raises(ValueError, match="exceed cash"):
        plan_orders(picks, {}, {"AAA": 50.0}, 100_000.0, 100.0, RISK, CFG, 9, MON)


def test_running_twice_sends_nothing_new(tmp_path: Path) -> None:
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    picks = parse_pick_file(listing("AAA,0.05,x"))
    orders = plan_orders(picks, {}, {"AAA": 50.0}, 100_000.0, 100_000.0, RISK, CFG, 9, MON)
    first = send_orders(
        broker,
        orders,
        tmp_path,
        NOW,
        "daily",
        dry_run=False,
        run_id="t",
        positions={},
        max_orders=5,
    )
    second = send_orders(
        broker,
        orders,
        tmp_path,
        NOW,
        "daily",
        dry_run=False,
        run_id="t",
        positions={},
        max_orders=5,
    )
    assert first[0].startswith("  sent") and second[0].startswith("  already sent")
    assert len(broker.open_orders()) == 1


def test_dry_run_sends_nothing(tmp_path: Path) -> None:
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    picks = parse_pick_file(listing("AAA,0.05,x"))
    orders = plan_orders(picks, {}, {"AAA": 50.0}, 100_000.0, 100_000.0, RISK, CFG, 9, MON)
    assert send_orders(
        broker, orders, tmp_path, NOW, "daily", dry_run=True, positions={}, max_orders=5
    )[0].startswith("  would")
    assert broker.open_orders() == [] and not record.opened_tickers(tmp_path, "daily")


def test_record_is_append_only(tmp_path: Path) -> None:
    picks = parse_pick_file(listing("AAA,0.05,x"))
    assert record.store_list(tmp_path, picks, NOW, 26) is True
    assert record.store_list(tmp_path, picks, NOW, 26) is False
    other = parse_pick_file(listing("AAA,0.04,x"))
    with pytest.raises(record.RecordError, match="not edited"):
        record.store_list(tmp_path, other, NOW, 26)
    with pytest.raises(record.RecordError, match="tz-aware"):
        record.store_list(tmp_path, picks, datetime(2026, 12, 4), 26)  # noqa: DTZ001
    path = tmp_path / record.LISTS
    path.write_text(path.read_text().replace("0.05", "0.04"))
    with pytest.raises(record.RecordError, match="verify"):
        record.stored_lists(tmp_path)


def test_stops_after_the_weeks(tmp_path: Path) -> None:
    record.store_list(tmp_path, parse_pick_file(listing("AAA,0.05,x")), NOW, 1)
    later = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-11"))
    with pytest.raises(record.RecordError, match="stops"):
        record.store_list(tmp_path, later, NOW, 1)


D = [date(2026, 12, 7), date(2026, 12, 8), date(2026, 12, 9), date(2026, 12, 10)]


def _mkt(
    opens: dict[date, float],
    closes: dict[date, float],
    *,
    divs: dict[date, float] | None = None,
    splits: dict[date, float] | None = None,
    delisted: tuple[date, bool] | None = None,
) -> Market:
    return Market(
        {"A": opens},
        {"A": closes},
        {"A": divs or {}},
        {"A": splits or {}},
        {"A": delisted} if delisted else {},
    )


def test_simulate_costs_dividends_turnover() -> None:
    m = _mkt(
        dict.fromkeys(D[:3], 100.0),
        dict(zip(D[:3], [100.0, 110.0, 99.0], strict=True)),
        divs={D[1]: 1.0},
    )
    out = simulate([Rebalance(D[0], {"A": 1.0})], m, D[:3], 1000.0, 10.0)
    assert out.turnover == [pytest.approx(0.4995)]
    shares = 1000.0 * (1 - 0.001) / 100.0  # room left for the 10 bp cost
    spare = 1000.0 - shares * 100.0 - shares * 100.0 * 0.001
    assert out.equity[D[0]] == pytest.approx(shares * 100.0 + spare)
    assert out.equity[D[1]] == pytest.approx(shares * 110.0 + shares * 1.0 + spare)


def test_a_split_does_not_change_the_value() -> None:
    m = _mkt({D[0]: 100.0, D[1]: 50.0}, {D[0]: 100.0, D[1]: 50.0}, splits={D[1]: 2.0})
    out = simulate([Rebalance(D[0], {"A": 1.0})], m, D[:2], 1000.0, 0.0)
    assert out.equity[D[1]] == pytest.approx(out.equity[D[0]])


def test_a_missing_price_is_carried_and_flagged() -> None:
    m = _mkt({D[0]: 100.0}, {D[0]: 100.0, D[2]: 100.0})
    out = simulate([Rebalance(D[0], {"A": 1.0})], m, D[:3], 1000.0, 0.0)
    assert out.equity[D[1]] == pytest.approx(1000.0) and out.carried == {"A": 1}


def test_delisting_closes_out_at_last_close_or_zero_for_bankruptcy() -> None:
    bars = {D[0]: 100.0, D[1]: 120.0}
    for bankrupt, final in ((False, 1200.0), (True, 0.0)):
        m = _mkt(bars, bars, delisted=(D[2], bankrupt))
        out = simulate([Rebalance(D[0], {"A": 1.0})], m, D[:4], 1000.0, 0.0)
        assert out.equity[D[3]] == pytest.approx(final) and out.delisted == {"A": D[2]}


def test_drawdown_beta_percentile() -> None:
    assert max_drawdown([100, 120, 90, 130]) == pytest.approx(0.25)
    assert beta([0.02, -0.02, 0.04], [0.01, -0.01, 0.02]) == pytest.approx(2.0)
    assert percentile(5.0, [1.0, 2.0, 9.0, 3.0]) == 0.75


def test_control_is_reproducible_and_matched() -> None:
    plan = [Rebalance(MON, {"A": 0.05, "B": 0.03})]
    pool = {MON: [f"T{i}" for i in range(30)]}
    one, two = draw_paths(plan, pool, 5, seed=7), draw_paths(plan, pool, 5, seed=7)
    assert one == two and one != draw_paths(plan, pool, 5, seed=8)
    assert all(sorted(p[0].weights.values()) == [0.03, 0.05] for p in one)
    assert len({tuple(p[0].weights) for p in one}) > 1


def test_no_llm_import() -> None:
    for path in Path(__file__).resolve().parents[1].glob("src/tradepartner/picks/*.py"):
        for node in ast.walk(ast.parse(path.read_text())):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else []
            if isinstance(node, ast.ImportFrom):
                names = [node.module or "", *(a.name for a in node.names)]
            assert not any("research" in n.split(".") or "llm" in n for n in names), path


def test_one_list_per_week_and_last_session(tmp_path: Path) -> None:
    record.store_list(tmp_path, parse_pick_file(listing("AAA,0.05,x")), NOW, 26)
    thu = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-03"))
    with pytest.raises(record.RecordError, match="one list per week"):
        record.store_list(tmp_path, thu, NOW, 26)
    assert any("last session" in p for p in validate(thu, {}, CFG, RISK, order_session=FRI))


def test_opened_is_per_book(tmp_path: Path) -> None:
    record.note_opened(tmp_path, "daily", "AAA", NOW)
    assert record.opened_tickers(tmp_path, "daily") == {"AAA"}
    assert record.opened_tickers(tmp_path, "other") == set()


def _store_with_bars(settings: Settings, tickers: list[str], days: int = 29) -> None:
    import duckdb

    from tradepartner.store.schema import init_schema

    path = settings.store.path
    sessions = [date(2026, 11, 6) + timedelta(days=i) for i in range(days)]
    sessions = [d for d in sessions if d.weekday() < 5]
    with duckdb.connect(path) as conn:
        init_schema(conn)
        for t in tickers:
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) "
                "VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, 'x', 'snapshot')",
                [t, t, datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 1, tzinfo=UTC)],
            )
            for d in sessions:
                at = datetime(d.year, d.month, d.day, 21, 30, tzinfo=UTC)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, "
                    "known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, 50, 51, 49, 50, 1000000, ?, ?, 'x', 'bar')",
                    [t, d, at, at],
                )


def test_run_end_to_end(settings: Settings, tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    _store_with_bars(settings, ["AAA"])
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    app = cli.make_app(
        settings=lambda: settings,
        clock=lambda: NOW,
        broker=lambda s, c, b: broker,
    )
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    run = ["picks", "run", "--file", str(f)]
    dry = CliRunner().invoke(app, run)
    assert dry.exit_code == 0, dry.output
    assert "would buy AAA" in dry.output and broker.open_orders() == []
    assert not (tmp_path / "data" / "picks" / record.LISTS).exists()
    sent = CliRunner().invoke(app, [*run, "--no-dry-run"])
    assert sent.exit_code == 0 and "sent buy AAA" in sent.output, sent.output
    again = CliRunner().invoke(app, [*run, "--no-dry-run"])
    assert "already sent" in again.output and len(broker.open_orders()) == 1
    assert len(record.stored_lists(tmp_path / "data" / "picks")) == 1


def test_report_scores_book_benchmarks_and_control(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    monkeypatch.setenv("PICKS_CONTROL_DRAWS", "3")
    _store_with_bars(settings, ["AAA", "BBB", "CCC", "SPY", "QQQ"], days=36)
    record.store_list(tmp_path / "data" / "picks", parse_pick_file(listing("AAA,0.05,x")), NOW, 26)
    later = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: later)
    out = CliRunner().invoke(app, ["picks", "report"])
    assert out.exit_code == 0, out.output
    for word in ("book", "SPY", "QQQ", "beta to SPY", "random control (3 paths", "m1"):
        assert word in out.output, out.output


def test_pack_pure_pieces() -> None:
    from tradepartner.picks.pack import (
        distance_from_high,
        holdings,
        recent_actions,
        trailing_returns,
    )

    series = {date(2026, 12, 1) - timedelta(days=i): 500.0 - i for i in range(0, 400)}
    r = trailing_returns(series, date(2026, 12, 1))
    assert r["ret_1w"] == pytest.approx(500 / 493 - 1) and r["ret_12m"] is not None
    assert trailing_returns({date(2026, 12, 1): 5.0}, date(2026, 12, 1))["ret_1m"] is None
    assert distance_from_high(
        {date(2026, 11, 1): 10.0, date(2026, 12, 1): 8.0}, date(2026, 12, 1)
    ) == pytest.approx(-0.2)
    assert "split 2@2026-11-20" in recent_actions(
        [("split", date(2026, 11, 20), 2.0)], date(2026, 12, 1)
    )
    lists = [parse_pick_file(listing("AAA,0.05,first"))]
    h = holdings(
        lists,
        {FRI: MON},
        {"AAA": {MON: 10.0}},
        {"AAA": {MON: 10.0, date(2026, 12, 8): 11.0}},
        date(2026, 12, 8),
    )
    assert h[0].entry_price == 10.0 and h[0].ret == pytest.approx(0.1) and h[0].reason == "first"


def _pack_store(settings: Settings) -> None:
    import duckdb

    _store_with_bars(settings, ["AAA"], days=36)
    odd = datetime(2026, 12, 10, 8, tzinfo=UTC)
    early, late = datetime(2026, 11, 1, tzinfo=UTC), datetime(2026, 12, 10, 8, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE prices_daily SET close = 99 WHERE session > '2026-12-08'")
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', 'split', '2026-12-09', 2, ?, ?, 'x', 'action')",
            [odd, odd],
        )
        conn.execute(
            "INSERT INTO securities (security_id, cik, name, known_at, ingested_at, source, "
            "provenance) VALUES ('AAA', '0001', 'Aaa Inc', ?, ?, 'x', 'snapshot')",
            [early, early],
        )
        for known, end, value in ((early, "2026-09-30", 111.0), (late, "2026-12-31", 999.0)):
            conn.execute(
                "INSERT INTO statement_facts VALUES ('0001', 'revenue', 'Revenues', "
                "'2026-07-01', ?, 90, ?, 'USD', '10-Q', ?, 'reported', FALSE, ?, ?, 'x', 'filing')",
                [end, value, f"acc-{end}", known, known],
            )
        for known, form in ((early, "10-Q"), (late, "10-K")):
            conn.execute(
                "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, "
                "accepted_at, listed_on, known_at, ingested_at, source, provenance) "
                "VALUES ('0001', ?, ?, 'Aaa', ?, ?, ?, ?, ?, 'x', 'filing')",
                [f"a-{form}", form, known.date(), known, known.date(), known, known],
            )


def test_pack_writes_file_and_never_shows_later_facts(settings: Settings, tmp_path: Path) -> None:
    import csv

    from typer.testing import CliRunner

    from tradepartner import cli

    _pack_store(settings)
    record.store_list(
        tmp_path / "data" / "picks", parse_pick_file(listing("AAA,0.05,why")), NOW, 26
    )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: now)
    out = tmp_path / "pack.csv"
    res = CliRunner().invoke(app, ["picks", "pack", "--as-of", "2026-12-08", "--out", str(out)])
    assert res.exit_code == 0, res.output
    row = next(csv.DictReader(out.open()))
    assert row["ticker"] == "AAA" and row["name"] == "Aaa Inc"
    assert float(row["revenue_quarter"]) == 111.0 and row["last_filing_form"] == "10-Q"
    assert row["revenue_quarter_period_end"] == "2026-09-30" and row["revenue_ttm"] == ""
    assert (
        row["revenue_ttm_reason"] == "no quarter ending 2026-06-30 (four abutting quarters needed)"
    )
    text = out.read_text()
    assert "999" not in text and "10-K" not in text and "split" not in text
    assert float(row["close"]) == 50.0 and row["recent_actions"] == ""
    md = out.with_suffix(".md").read_text()
    assert "latest price session: 2026-12-08" in md, md
    assert "2026-11-01" in md, md
    assert "AAA" in md and "why" in md  # the book's holding with its reason
    assert (
        "not in the store at all" in md and "sec_forms_read_enabled" in md
    )  # net_income etc. are not stored


def test_pack_detail_for_one_ticker(settings: Settings) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    _pack_store(settings)
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: now)
    res = CliRunner().invoke(app, ["picks", "pack", "--ticker", "aaa", "--as-of", "2026-12-08"])
    assert res.exit_code == 0, res.output
    assert "111" in res.output and "10-Q" in res.output and "999" not in res.output


def test_insider_net_pure() -> None:
    from tradepartner.picks.pack import Form4Row, insider_net, recent_filings

    rows = [
        Form4Row("f1", "P", "A", 100.0, 10.0, date(2026, 12, 1)),
        Form4Row("f2", "S", "D", 40.0, 10.0, date(2026, 11, 20)),
        Form4Row("f1", "A", "A", 999.0, None, date(2026, 12, 1)),  # an award, not counted
        Form4Row("f3", "P", "A", 5.0, 10.0, date(2026, 9, 1)),  # outside 90 days
    ]
    out = insider_net(rows, date(2026, 12, 5))
    assert out["insider_net_shares_30d"] == 60.0 and out["insider_net_usd_90d"] == 600.0
    assert out["insiders_90d"] == 2.0
    assert recent_filings(
        [(datetime(2026, 12, 1, tzinfo=UTC), "2.02,9.01")], date(2026, 12, 5), 30
    ) == (
        1,
        "2.02,9.01",
    )


def test_pack_form4_only_known_by_as_of(tmp_path: Path) -> None:
    import csv

    import duckdb
    from typer.testing import CliRunner

    from tradepartner import cli

    st = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "s.duckdb")},
        events={"sec_forms_read_enabled": True},
    )
    _pack_store(st)
    with duckdb.connect(st.store.path) as conn:
        for acc, known, tdate, shares in (
            ("f4-a", datetime(2026, 12, 2, 15, tzinfo=UTC), "2026-12-01", 100),
            ("f4-b", datetime(2026, 12, 20, 15, tzinfo=UTC), "2026-12-19", 7777),
        ):
            conn.execute(
                "INSERT INTO sec_form4_transactions VALUES (?, '0001', 'ins1', 0, TRUE, FALSE, "
                "FALSE, FALSE, ?, NULL, 'P', 'A', ?, 10, NULL, 'D', 'Common', NULL, ?, ?, ?, "
                "'x', 'filing')",
                [acc, tdate, shares, known, known, known],
            )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: st, clock=lambda: now)
    out = tmp_path / "p.csv"
    res = CliRunner().invoke(app, ["picks", "pack", "--as-of", "2026-12-08", "--out", str(out)])
    assert res.exit_code == 0, res.output
    row = next(csv.DictReader(out.open()))
    assert float(row["insider_net_shares_30d"]) == 100.0 and "7777" not in out.read_text()
    assert "sec_form4_transactions: 1 rows" in out.with_suffix(".md").read_text()


def test_run_refuses_once_the_entry_session_has_opened(settings: Settings, tmp_path: Path) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    _store_with_bars(settings, ["AAA"])
    midday = datetime(2026, 12, 7, 17, 0, tzinfo=UTC)  # Monday 12:00 New York
    broker = FakeBroker(clock=lambda: midday, price_of=lambda s: 50.0, paper=True)
    app = cli.make_app(
        settings=lambda: settings, clock=lambda: midday, broker=lambda s, c, b: broker
    )
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--no-dry-run"])
    assert res.exit_code == 1 and "has opened" in res.output
    assert broker.open_orders() == []


def test_a_cancelled_or_redated_split_is_not_applied(settings: Settings) -> None:
    import duckdb

    from tradepartner.picks.commands import load_series

    _store_with_bars(settings, ["AAA"], days=36)
    t1, t2, t3 = (datetime(2026, 11, d, 12, tzinfo=UTC) for d in (10, 12, 14))
    with duckdb.connect(settings.store.path) as conn:
        rows = [("2026-12-02", t1, False), ("2026-12-03", t2, False), ("2026-12-03", t3, True)]
        for ex, known, cancelled in rows:
            conn.execute(
                "INSERT INTO corporate_actions (security_id, action_type, ex_date, "
                "ratio_or_amount, source_action_id, cancelled, known_at, ingested_at, source, "
                "provenance) VALUES ('AAA', 'split', ?, 2, 'ev1', ?, ?, ?, 'x', 'action')",
                [ex, cancelled, known, known],
            )
        got = load_series(conn, ["AAA"], date(2026, 11, 6), datetime(2026, 12, 20, tzinfo=UTC))
    assert got.splits["AAA"] == {}


def test_eligible_rows_has_one_row_per_security_with_a_revised_listing(settings: Settings) -> None:
    import duckdb

    from tradepartner.picks.commands import eligible_rows

    _store_with_bars(settings, ["AAA"], days=36)
    revised = datetime(2026, 12, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
            "ingested_at, source, provenance) "
            "VALUES ('AAA', 'AAB', 'NYSE', '2020-01-01', ?, ?, 'x', 'snapshot')",
            [revised, revised],
        )
        rows = eligible_rows(conn, date(2026, 12, 4), datetime(2026, 12, 5, tzinfo=UTC), CFG)
    assert [r[1] for r in rows] == ["AAB"]  # the revision known by then wins, once


def test_holding_return_is_split_adjusted(settings: Settings, tmp_path: Path) -> None:
    import duckdb

    from tradepartner.picks import pack_cmd

    _store_with_bars(settings, ["AAA"], days=36)
    known = datetime(2026, 12, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE prices_daily SET open = 25, close = 25 WHERE session >= '2026-12-08'")
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', 'split', '2026-12-08', 2, ?, ?, 'x', 'action')",
            [known, known],
        )
    cfg = PicksConfig(data_dir="picks")
    record.store_list(tmp_path / "picks", parse_pick_file(listing("AAA,0.05,x")), NOW, 26)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        held, unknown = pack_cmd._holdings(
            conn, settings, cfg, date(2026, 12, 11), datetime(2026, 12, 12, tzinfo=UTC)
        )
    assert not unknown
    assert held[0].ret == pytest.approx(0.0)  # 50 -> 25 across a 2:1 split is flat


def _one_buy(tmp_path: Path) -> tuple[FakeBroker, list]:  # type: ignore[type-arg]
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets=FakeBroker.active_assets("AAA"),
        paper=True,
    )
    picks = parse_pick_file(listing("AAA,0.05,x"))
    return broker, plan_orders(picks, {}, {"AAA": 50.0}, 100_000.0, 100_000.0, RISK, CFG, 9, MON)


def test_a_zero_cap_refuses_every_order(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    broker, orders = _one_buy(tmp_path)
    with pytest.raises(Refused, match="cap"):
        send_orders(
            broker,
            orders,
            tmp_path,
            NOW,
            "daily",
            dry_run=False,
            run_id="t",
            positions={},
            max_orders=0,
        )
    assert broker.open_orders() == []


def test_a_refused_batch_marks_nothing_opened(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    broker, orders = _one_buy(tmp_path)
    with pytest.raises(Refused):
        send_orders(
            broker,
            orders,
            tmp_path,
            NOW,
            "daily",
            dry_run=False,
            run_id="t",
            positions={},
            max_orders=0,
        )
    assert record.opened_tickers(tmp_path, "daily") == set()
    send_orders(
        broker,
        orders,
        tmp_path,
        NOW,
        "daily",
        dry_run=False,
        run_id="t",
        positions={},
        max_orders=5,
    )
    assert record.opened_tickers(tmp_path, "daily") == {"AAA"}


# ---- multi-book: profiles, shorts, daily cadence, per-book records, event pack ----

SHORT_OK = Asset(True, True, "active", None, shortable=True, easy_to_borrow=True)
WED = date(2026, 12, 2)


def fast_cfg() -> PicksConfig:
    return PicksConfig().select("fast")


def check_fast(text: str, facts: dict[str, Facts], **kw: object) -> list[str]:
    return validate(parse_pick_file(text), facts, fast_cfg(), RISK, order_session=MON, **kw)  # type: ignore[arg-type]


def short_facts(store: bool | None = True, asset: Asset = SHORT_OK) -> Facts:
    return Facts(asset, 50.0, FRI, 9e6, store)


def test_the_two_profiles_as_built() -> None:
    slow, fast = PicksConfig().books["slow"], PicksConfig().books["fast"]
    assert (slow.account, slow.cadence, slow.max_names, slow.max_weight, slow.allow_short) == (
        "daily",
        "weekly",
        20,
        None,
        False,
    )
    assert slow.max_lists == 26 and slow.max_hold_sessions is None
    assert (fast.account, fast.cadence, fast.max_names, fast.max_weight, fast.allow_short) == (
        "main",
        "daily",
        20,
        0.05,
        True,
    )
    assert (fast.max_gross, fast.max_net, fast.min_net, fast.max_hold_sessions) == (
        1.0,
        1.0,
        -0.3,
        5,
    )
    assert PicksConfig().book_id == "daily" and fast_cfg().book_id == "main"
    assert PicksConfig().profile == slow


def test_books_never_share_an_account_or_a_folder() -> None:
    from pydantic import ValidationError

    from tradepartner.picks.rules import BookProfile

    one = BookProfile(account="daily", cadence="daily", max_names=5, max_lists=5, subdir="a")
    two = BookProfile(account="daily", cadence="daily", max_names=5, max_lists=5, subdir="b")
    with pytest.raises(ValidationError, match="share an account"):
        PicksConfig(books={"x": one, "y": two}, book="x")
    other = BookProfile(account="main", cadence="daily", max_names=5, max_lists=5, subdir="a")
    with pytest.raises(ValidationError, match="records folder"):
        PicksConfig(books={"x": one, "y": other}, book="x")
    from tradepartner.picks.rules import Refused

    with pytest.raises(Refused, match="unknown book"):
        PicksConfig().select("nope")


def test_the_slow_book_still_refuses_a_short_and_a_non_friday() -> None:
    assert any("long only" in p for p in check(listing("AAA,-0.05,x"), {"AAA": good()}))


def test_fast_book_takes_a_short_only_when_store_and_broker_agree() -> None:
    text = listing("AAA,0.05,up", "BBB,-0.05,down")
    both = {"AAA": good(), "BBB": short_facts()}
    assert check_fast(text, both) == []
    assert any("store" in p for p in check_fast(text, {**both, "BBB": short_facts(store=False)}))
    assert any("store" in p for p in check_fast(text, {**both, "BBB": short_facts(store=None)}))
    hard = Asset(True, True, "active", None, shortable=True, easy_to_borrow=False)
    assert any("broker" in p for p in check_fast(text, {**both, "BBB": short_facts(asset=hard)}))


def test_fast_book_exposure_limits() -> None:
    names = [f"S{i}" for i in range(8)]
    facts = {n: short_facts() for n in names}
    # eight 5% shorts: net -0.40 is under -0.3
    assert any(
        "net exposure" in p and "under" in p
        for p in check_fast(listing(*(f"{n},-0.05,x" for n in names)), facts)
    )
    # 20 longs at 5% = gross 1.0 passes; a 21st name is refused
    longs = [f"L{i:02d}" for i in range(21)]
    lf = {n: good() for n in longs}
    assert check_fast(listing(*(f"{n},0.05,x" for n in longs[:20])), lf) == []
    assert any("max_names" in p for p in check_fast(listing(*(f"{n},0.05,x" for n in longs)), lf))
    # net over the cap: 12 longs of 0.05 = 0.6 is fine, but cap net at 0.5 in a copy
    over = check_fast(listing("AAA,0.06,x"), {"AAA": good()})
    assert any("over cap" in p for p in over)


def test_a_daily_list_may_be_dated_any_session() -> None:
    wed = listing("AAA,0.05,x").replace("12-04", "12-02")
    facts = {"AAA": Facts(OK, 50.0, WED, 9e6)}
    assert (
        validate(parse_pick_file(wed), facts, fast_cfg(), RISK, order_session=date(2026, 12, 3))
        == []
    )
    sat = listing("AAA,0.05,x").replace("12-04", "12-05")
    assert any(
        "trading session" in p
        for p in validate(parse_pick_file(sat), {}, fast_cfg(), RISK, order_session=MON)
    )
    assert any(
        "last session" in p
        for p in validate(parse_pick_file(wed), facts, CFG, RISK, order_session=date(2026, 12, 3))
    )


def test_sector_cap_binds_only_named_sectors() -> None:
    from pydantic import ValidationError  # noqa: F401

    from tradepartner.picks.rules import BookProfile

    prof = BookProfile(
        account="main", cadence="daily", max_names=5, max_lists=5, sector_cap=0.06, subdir="s"
    )
    cfg = PicksConfig(books={"s": prof}, book="s")
    text = listing("AAA,0.05,x", "BBB,0.05,y", "CCC,0.05,z")
    facts = {t: good() for t in ("AAA", "BBB", "CCC")}
    sectors = {"AAA": "73", "BBB": "73", "CCC": None}
    got = validate(parse_pick_file(text), facts, cfg, RISK, order_session=MON, sectors=sectors)
    assert [p for p in got if "sector" in p] == ["sector 73: weight 0.1000 over sector cap 0.06"]
    assert not any(
        "sector" in p for p in validate(parse_pick_file(text), facts, cfg, RISK, order_session=MON)
    )


def lst(day: date, *rows: tuple[str, float]) -> PickList:
    from tradepartner.picks.rules import Pick

    return PickList(day, tuple(Pick(t, w, "r") for t, w in rows), "m", "p")


SESS = [date(2026, 11, 30), *(date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8, 9, 10))]


def test_a_position_is_closed_after_the_holding_limit_and_stays_out_until_dropped() -> None:
    from tradepartner.picks.rules import aged_out

    lists = [lst(d, ("AAA", 0.05)) for d in SESS[:7]]
    # list of Dec 4 orders Dec 7: held Dec 1, 2, 3, 4 = 4 sessions
    assert aged_out(lists[:4], lists[4], date(2026, 12, 7), 5) == set()
    # list of Dec 7 orders Dec 8: held Dec 1, 2, 3, 4, 7 = 5 sessions
    assert aged_out(lists[:5], lists[5], date(2026, 12, 8), 5) == {"AAA"}
    # still named the next day: still out
    assert aged_out(lists[:6], lists[6], date(2026, 12, 9), 5) == {"AAA"}
    # a list that drops it ends the run; naming it again is a fresh entry
    again = [*lists[:7], lst(date(2026, 12, 9), ("BBB", 0.05))]
    assert aged_out(again, lst(date(2026, 12, 10), ("AAA", 0.05)), date(2026, 12, 11), 5) == set()
    # no limit, no aging; a flip of side is a fresh run
    assert aged_out(lists[:5], lists[5], date(2026, 12, 8), None) == set()
    assert aged_out(lists[:5], lst(SESS[5], ("AAA", -0.05)), date(2026, 12, 8), 5) == set()


def test_effective_targets_drop_aged_names_and_close_a_flip() -> None:
    from tradepartner.picks.rules import effective_targets

    lists = [lst(d, ("AAA", 0.05)) for d in SESS[:6]]
    got = effective_targets(lists, 5)
    assert got[4] == {"AAA": 0.05} and got[5] == {}
    flip = effective_targets([lst(SESS[0], ("AAA", 0.05)), lst(SESS[1], ("AAA", -0.05))], None)
    assert flip == [{"AAA": 0.05}, {}]  # closes now, opens on the next list


def fast_plan(rows: str, positions: dict[str, float], prices: dict[str, float], **kw: object):  # type: ignore[no-untyped-def]
    picks = parse_pick_file(listing(*rows.split(";")))
    return plan_orders(
        picks,
        positions,
        prices,
        100_000.0,
        100_000.0,
        RISK,
        fast_cfg(),
        9,
        MON,
        **kw,  # type: ignore[arg-type]
    )


def test_plan_opens_covers_and_trims_shorts_in_whole_shares() -> None:
    from tradepartner.adapters.broker import PositionIntent

    px = {"AAA": 33.33, "BBB": 50.0, "CCC": 20.0}
    opened = fast_plan("AAA,-0.05,x", {}, px)
    (o,) = opened
    assert o.request.side is Side.SELL and o.note == "short"
    assert o.request.position_intent is PositionIntent.SELL_TO_OPEN
    assert o.request.quantity == 150.0  # 5000 / 33.33 = 150.01, never fractional
    covered = fast_plan("AAA,0.05,x", {"BBB": -100.0}, {**px})
    cover = next(c for c in covered if c.request.symbol == "BBB")
    assert cover.request.side is Side.BUY and cover.request.quantity == 100.0
    assert cover.request.position_intent is PositionIntent.BUY_TO_CLOSE and cover.note == "cover"
    trim = fast_plan("BBB,-0.025,x", {"BBB": -100.0}, px)  # 5000 short held, 2500 wanted
    assert trim[0].request.quantity == 50.0 and trim[0].note == "cover"
    more = fast_plan("BBB,-0.05,x", {"BBB": -40.0}, px)  # 2000 held, 5000 wanted
    assert more[0].request.quantity == 60.0 and more[0].note == "short"


def test_a_flip_only_closes_this_session() -> None:
    px = {"AAA": 50.0, "BBB": 50.0}
    to_short = fast_plan("AAA,-0.05,x", {"AAA": 100.0}, px)
    assert [(o.request.symbol, o.request.side, o.note) for o in to_short] == [
        ("AAA", Side.SELL, "sell")
    ]
    to_long = fast_plan("AAA,0.05,x", {"AAA": -100.0}, px)
    assert [(o.request.symbol, o.request.side, o.note) for o in to_long] == [
        ("AAA", Side.BUY, "cover")
    ]


def test_an_aged_name_is_closed_though_the_list_names_it() -> None:
    orders = fast_plan("AAA,0.05,x", {"AAA": 100.0}, {"AAA": 50.0}, aged=frozenset({"AAA"}))
    assert [(o.request.side, o.request.quantity) for o in orders] == [(Side.SELL, 100.0)]
    assert fast_plan("AAA,0.05,x", {}, {"AAA": 50.0}, aged=frozenset({"AAA"})) == []


def test_covers_count_against_cash() -> None:
    with pytest.raises(ValueError, match="exceed cash"):
        plan_orders(
            parse_pick_file(listing("BBB,0.05,x")),
            {"AAA": -1000.0},
            {"AAA": 50.0, "BBB": 50.0},
            100_000.0,
            1_000.0,
            RISK,
            fast_cfg(),
            9,
            MON,
        )


def _short_broker() -> FakeBroker:
    return FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        auto_fill=False,
        assets={"AAA": SHORT_OK, "BBB": SHORT_OK},
        paper=True,
    )


def test_a_short_is_sent_filled_and_covered_through_the_wrapper(tmp_path: Path) -> None:
    b = _short_broker()
    prices = {"AAA": 50.0, "BBB": 50.0}
    opening = plan_orders(
        parse_pick_file(listing("AAA,-0.05,x")), {}, prices, 100_000.0, 100_000.0, RISK,
        fast_cfg(), 9, MON,
    )  # fmt: skip
    sent = send_orders(
        b, opening, tmp_path, NOW, "main", dry_run=False, run_id="t",
            positions={}, max_orders=5,
        allow_short=True,
    )  # fmt: skip
    assert sent == ["  sent short AAA 100.0 sh"]
    b.simulate_fill(opening[0].request.client_order_id)
    held = {s: p.quantity for s, p in b.positions().items()}
    assert held == {"AAA": -100.0}
    closing = plan_orders(
        parse_pick_file(listing("BBB,0.05,x")), held, prices, 100_000.0, 100_000.0, RISK,
        fast_cfg(), 9, date(2026, 12, 8),
    )  # fmt: skip
    out = send_orders(
        b, closing, tmp_path, NOW, "main", dry_run=False, run_id="t", positions=held, max_orders=5,
        allow_short=True,
    )  # fmt: skip
    assert out[0] == "  sent cover AAA 100.0 sh" and out[1].startswith("  sent buy BBB")
    assert record.opened_tickers(tmp_path, "main") == {"AAA", "BBB"}


def test_a_book_that_may_not_short_cannot_send_one(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    b = _short_broker()
    orders = plan_orders(
        parse_pick_file(listing("AAA,-0.05,x")), {}, {"AAA": 50.0}, 100_000.0, 100_000.0, RISK,
        fast_cfg(), 9, MON,
    )  # fmt: skip
    with pytest.raises(Refused, match="short sale"):
        send_orders(
            b, orders, tmp_path, NOW, "daily", dry_run=False, run_id="t", positions={}, max_orders=5
        )
    assert b.open_orders() == [] and record.opened_tickers(tmp_path, "daily") == set()


def test_the_wrapper_refuses_a_cover_above_the_short_and_a_fractional_short() -> None:
    from tradepartner.adapters.broker import OrderRequest, PositionIntent
    from tradepartner.execution.wrapper import SuppliedOrderError, submit_supplied_orders

    b = _short_broker()

    def go(req: OrderRequest, held: dict[str, float]) -> object:
        return submit_supplied_orders(
            b, [req], positions=held, max_orders=5, quantity_decimals=9, allow_short=True
        )

    over = OrderRequest(
        "c1", "AAA", Side.BUY, quantity=11.0, position_intent=PositionIntent.BUY_TO_CLOSE
    )
    with pytest.raises(SuppliedOrderError, match="within the short"):
        go(over, {"AAA": -10.0})
    frac = OrderRequest(
        "s1", "AAA", Side.SELL, quantity=1.5, position_intent=PositionIntent.SELL_TO_OPEN
    )
    with pytest.raises(SuppliedOrderError, match="whole shares"):
        go(frac, {})
    flip = OrderRequest(
        "s2", "AAA", Side.SELL, quantity=5.0, position_intent=PositionIntent.SELL_TO_OPEN
    )
    with pytest.raises(SuppliedOrderError, match="not allowed"):
        go(flip, {"AAA": 10.0})  # a short open on top of a long is a flip: never


def test_a_short_earns_the_fall_and_pays_the_dividend() -> None:
    m = _mkt(
        dict.fromkeys(D[:3], 100.0),
        dict(zip(D[:3], [100.0, 90.0, 90.0], strict=True)),
        divs={D[2]: 1.0},
    )
    out = simulate([Rebalance(D[0], {"A": -1.0})], m, D[:3], 1000.0, 0.0)
    assert out.equity[D[0]] == pytest.approx(1000.0)
    assert out.equity[D[1]] == pytest.approx(1100.0)  # 10 shares short, 10 points down
    assert out.equity[D[2]] == pytest.approx(1090.0)  # and 10 x $1 dividend paid
    assert out.gross[D[0]] == pytest.approx(1.0) and out.net[D[0]] == pytest.approx(-1.0)
    assert out.net[D[1]] == pytest.approx(-900 / 1100)


def test_a_short_through_a_split_and_a_delisting() -> None:
    m = _mkt({D[0]: 100.0, D[1]: 50.0}, {D[0]: 100.0, D[1]: 50.0}, splits={D[1]: 2.0})
    out = simulate([Rebalance(D[0], {"A": -0.5})], m, D[:2], 1000.0, 0.0)
    assert out.equity[D[1]] == pytest.approx(out.equity[D[0]])
    bars = {D[0]: 100.0, D[1]: 120.0}
    gone = simulate(
        [Rebalance(D[0], {"A": -0.5})], _mkt(bars, bars, delisted=(D[2], True)), D[:4], 1000.0, 0.0
    )
    assert gone.equity[D[3]] == pytest.approx(1000.0 + 500.0)  # a bankrupt short keeps its proceeds


def test_a_daily_book_is_scored_session_by_session_with_costs() -> None:
    m = _mkt(dict.fromkeys(D[:4], 100.0), dict.fromkeys(D[:4], 100.0))
    plan = [Rebalance(d, {"A": 0.5 if i % 2 == 0 else -0.5}) for i, d in enumerate(D[:4])]
    out = simulate(plan, m, D[:4], 1000.0, 10.0)
    assert len(out.turnover) == 4 and out.equity[D[3]] < 1000.0  # flat prices, costs bite


def test_control_matches_long_and_short_counts_and_weights() -> None:
    plan = [Rebalance(MON, {"A": 0.05, "B": -0.03, "C": -0.02})]
    pool = {MON: [f"T{i}" for i in range(30)]}
    shortable = {MON: [f"T{i}" for i in range(5)]}
    paths = draw_paths(plan, pool, 25, seed=3, short_universe_on=shortable)
    assert paths == draw_paths(plan, pool, 25, seed=3, short_universe_on=shortable)
    for p in paths:
        w = p[0].weights
        assert sorted(w.values()) == [-0.03, -0.02, 0.05] and len(w) == 3
        assert all(t in shortable[MON] for t, x in w.items() if x < 0)
        assert sum(1 for x in w.values() if x > 0) == 1


def test_daily_lists_may_share_a_week_and_the_limit_counts_lists(tmp_path: Path) -> None:
    mon = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-07"))
    tue = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-08"))
    assert record.store_list(tmp_path, mon, NOW, 2, weekly=False) is True
    assert record.store_list(tmp_path, tue, NOW, 2, weekly=False) is True
    with pytest.raises(record.RecordError, match="one list per week"):
        record.store_list(tmp_path / "w", mon, NOW, 5)
        record.store_list(tmp_path / "w", tue, NOW, 5)
    wed = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-09"))
    with pytest.raises(record.RecordError, match="stops"):
        record.store_list(tmp_path, wed, NOW, 2, weekly=False)


def _app(settings: Settings, broker: FakeBroker, seen: list[str], now: datetime = NOW):  # type: ignore[no-untyped-def]
    from tradepartner import cli

    def make(s: Settings, c: object, book: str) -> FakeBroker:
        seen.append(book)
        return broker

    return cli.make_app(settings=lambda: settings, clock=lambda: now, broker=make)  # type: ignore[arg-type]


def _borrow(settings: Settings, rows: list[tuple[str, bool, bool]]) -> None:
    import duckdb

    known = datetime(2026, 12, 1, 12, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        for sym, short, easy in rows:
            conn.execute(
                "INSERT INTO borrow_status VALUES (?, ?, 'NYSE', 'active', TRUE, TRUE, ?, ?, 'x', "
                "TRUE, TRUE, ?, ?, 'x', 'snapshot')",
                [f"id-{sym}", sym, short, easy, known, known],
            )


def test_the_fast_book_runs_on_the_main_account_with_its_own_records(
    settings: Settings, tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    _store_with_bars(settings, ["AAA", "SHRT"])
    _borrow(settings, [("SHRT", True, True), ("AAA", False, False)])
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, auto_fill=False, paper=True,
        assets={"AAA": OK, "SHRT": SHORT_OK},
    )  # fmt: skip
    seen: list[str] = []
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,up", "SHRT,-0.05,down"))
    app = _app(settings, broker, seen)
    run = ["picks", "run", "--file", str(f), "--book", "fast"]
    dry = CliRunner().invoke(app, run)
    assert dry.exit_code == 0, dry.output
    assert "would buy AAA" in dry.output and "would short SHRT 100.0 sh" in dry.output
    sent = CliRunner().invoke(app, [*run, "--no-dry-run"])
    assert sent.exit_code == 0 and "sent short SHRT" in sent.output, sent.output
    assert seen[-1] == "main" and len(broker.open_orders()) == 2
    fast_dir = tmp_path / "data" / "picks" / "fast"
    assert len(record.stored_lists(fast_dir)) == 1
    assert not (tmp_path / "data" / "picks" / record.LISTS).exists()  # the slow book is untouched
    assert record.opened_tickers(fast_dir, "main") == {"AAA", "SHRT"}


def test_the_fast_book_refuses_a_short_the_store_does_not_mark_shortable(
    settings: Settings, tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    _store_with_bars(settings, ["SHRT"])
    _borrow(settings, [("SHRT", True, False)])  # shortable but hard to borrow
    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, paper=True, assets={"SHRT": SHORT_OK}
    )
    f = tmp_path / "list.txt"
    f.write_text(listing("SHRT,-0.05,x"))
    res = CliRunner().invoke(
        _app(settings, broker, []),
        ["picks", "run", "--file", str(f), "--book", "fast", "--no-dry-run"],
    )
    assert res.exit_code == 1 and "store" in res.output
    assert broker.open_orders() == []


def test_a_book_refuses_an_account_holding_what_it_did_not_open(
    settings: Settings, tmp_path: Path
) -> None:
    from typer.testing import CliRunner

    _store_with_bars(settings, ["AAA"])
    broker = FakeBroker(
        clock=lambda: NOW,
        price_of=lambda s: 50.0,
        paper=True,
        assets=FakeBroker.active_assets("AAA", "ZZZ"),
    )
    broker.submit(
        __import__("tradepartner.adapters.broker", fromlist=["x"]).OrderRequest(
            "seed", "ZZZ", Side.BUY, quantity=3.0
        )
    )
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    res = CliRunner().invoke(
        _app(settings, broker, []), ["picks", "run", "--file", str(f), "--book", "fast"]
    )
    # the guard's reconciliation now stops it first, on the same fact
    assert res.exit_code == 1 and "unknown_position ZZZ" in res.output


def test_an_unknown_book_is_refused(settings: Settings, tmp_path: Path) -> None:
    from typer.testing import CliRunner

    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    res = CliRunner().invoke(
        _app(settings, FakeBroker(clock=lambda: NOW, price_of=lambda s: 1.0, paper=True), []),
        ["picks", "run", "--file", str(f), "--book", "nope"],
    )
    assert res.exit_code == 1 and "unknown book" in res.output


def test_report_scores_a_fast_book_with_exposure(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    monkeypatch.setenv("PICKS_CONTROL_DRAWS", "3")
    _store_with_bars(settings, ["AAA", "BBB", "CCC", "SPY", "QQQ"], days=36)
    _borrow(settings, [(t, True, True) for t in ("AAA", "BBB", "CCC")])
    fast = tmp_path / "data" / "picks" / "fast"
    record.store_list(
        fast, parse_pick_file(listing("AAA,0.05,x", "BBB,-0.05,y")), NOW, 130, weekly=False
    )
    nxt = parse_pick_file(listing("AAA,0.05,x").replace("12-04", "12-07"))
    record.store_list(fast, nxt, datetime(2026, 12, 7, 22, tzinfo=UTC), 130, weekly=False)
    later = datetime(2026, 12, 14, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: later)
    out = CliRunner().invoke(app, ["picks", "report", "--book", "fast"])
    assert out.exit_code == 0, out.output
    for word in ("book fast (daily)", "exposure: gross", "net mean", "random control (3 paths"):
        assert word in out.output, out.output
    slow = CliRunner().invoke(app, ["picks", "report"])
    assert slow.exit_code == 1 and "no stored lists" in slow.output  # the books never mix


def test_etfs_are_in_the_eligible_universe(settings: Settings) -> None:
    import duckdb

    from tradepartner.picks.commands import eligible_rows

    _store_with_bars(settings, ["AAA", "ETFA"], days=29)
    known = datetime(2020, 1, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO classifications (security_id, sic, security_type, rule, known_at, "
            "ingested_at, source, provenance) VALUES ('ETFA', NULL, 'fund', 'title_fund', ?, ?, "
            "'x', 'snapshot')",
            [known, known],
        )
        rows = eligible_rows(conn, date(2026, 12, 4), datetime(2026, 12, 5, tzinfo=UTC), CFG)
    assert [r[1] for r in rows] == ["AAA", "ETFA"]


def test_event_pieces_are_pure_and_need_a_fresh_series() -> None:
    from tradepartner.picks.pack import movers, session_return, volume_ratio

    days = [
        d for d in (date(2026, 12, 1) + timedelta(days=i) for i in range(12)) if d.weekday() < 5
    ]
    s = {d: 100.0 + i for i, d in enumerate(days)}
    last = days[-1]
    assert session_return(s, last, 1) == pytest.approx(s[last] / s[days[-2]] - 1)
    assert session_return(s, last, 5) == pytest.approx(s[last] / s[days[-6]] - 1)
    assert session_return(s, last, 9) is None and session_return(s, date(2026, 12, 15), 1) is None
    vols = dict.fromkeys(days, 10.0) | {last: 50.0}
    assert volume_ratio(vols, last, 5) == pytest.approx(5.0)
    assert volume_ratio(vols, last, 20) is None
    gains, losses = movers({"A": 0.1, "B": -0.2, "C": 0.3, "D": -0.05}, 1)
    assert gains == [("C", 0.3)] and losses == [("B", -0.2)]


def test_a_missing_bar_never_stretches_a_one_day_move_or_the_volume_window() -> None:
    from tradepartner.picks.pack import session_return, volume_ratio

    days = [date(2026, 12, d) for d in (1, 2, 3, 4, 7, 8, 9)]
    gap = {d: 100.0 + i for i, d in enumerate(days) if d != date(2026, 12, 8)}
    assert session_return(gap, date(2026, 12, 9), 1) is None  # Dec 8 has no bar
    assert session_return(gap, date(2026, 12, 9), 2) is not None  # Dec 7 -> Dec 9 is two sessions
    vols = {d: 10.0 for d in days if d != date(2026, 12, 3)} | {date(2026, 12, 9): 50.0}
    assert volume_ratio(vols, date(2026, 12, 9), 5) is None  # Dec 3 is inside the window
    assert volume_ratio(vols, date(2026, 12, 9), 3) == pytest.approx(5.0)


def _event_store(settings: Settings) -> None:
    import duckdb

    _store_with_bars(settings, ["AAA", "BBB", "CCC"], days=36)
    early = datetime(2020, 1, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "UPDATE prices_daily SET close = 60 "
            "WHERE security_id = 'BBB' AND session = '2026-12-10'"
        )
        conn.execute(
            "UPDATE prices_daily SET volume = 5000000 "
            "WHERE security_id = 'AAA' AND session = '2026-12-10'"
        )
        for sid, cik in (("AAA", "0001"), ("BBB", "0002"), ("CCC", "0003")):
            conn.execute(
                "INSERT INTO securities (security_id, cik, name, known_at, ingested_at, source, "
                "provenance) VALUES (?, ?, ?, ?, ?, 'x', 'snapshot')",
                [sid, cik, f"{sid} Inc", early, early],
            )
        events = [
            ("0001", "a1", "8-K", "2.02,9.01", datetime(2026, 12, 10, 15, tzinfo=UTC)),
            (
                "0002",
                "a2",
                "8-K",
                "5.02",
                datetime(2026, 12, 9, 10, tzinfo=UTC),
            ),  # before the previous close
            (
                "0003",
                "a3",
                "8-K",
                "2.02",
                datetime(2026, 12, 11, 2, tzinfo=UTC),
            ),  # after the as-of day
        ]
        for cik, acc, form, items, known in events:
            conn.execute(
                "INSERT INTO filing_events VALUES (?, ?, ?, ?, ?, ?, ?, 'x', 'filing')",
                [cik, acc, form, items, known, known, known],
            )
        for cik, form, known in (
            ("0002", "10-Q", datetime(2026, 12, 10, 12, tzinfo=UTC)),
            ("0003", "10-K", datetime(2026, 12, 11, 2, tzinfo=UTC)),  # not yet known at as_of
            ("0001", "10-K", datetime(2026, 11, 20, 12, tzinfo=UTC)),  # older than 2 sessions
        ):
            conn.execute(
                "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, "
                "accepted_at, listed_on, known_at, ingested_at, source, provenance) "
                "VALUES (?, ?, ?, 'x', ?, ?, ?, ?, ?, 'x', 'filing')",
                [cik, f"i-{cik}", form, known.date(), known, known.date(), known, known],
            )


def _pack(settings: Settings, book: str, as_of: str = "2026-12-10") -> str:
    from tradepartner.picks import pack_cmd

    pack_cmd.pack_picks(
        settings=lambda: settings,
        clock=lambda: datetime(2026, 12, 12, 12, tzinfo=UTC),
        as_of=as_of,
        out=None,
        ticker=None,
        echo=lambda _: None,
        book=book,
    )
    base = Path(settings.store.path).parent / "data" / "picks"
    base = base / ("fast" if book == "fast" else "")
    return (base / f"pack-{as_of}.md").read_text()


def test_the_fast_pack_adds_events_known_by_as_of(settings: Settings) -> None:
    _event_store(settings)
    md = _pack(settings, "fast")
    assert "## Events as of 2026-12-10" in md
    one_day = md.split("### Largest 1-day moves")[1].split("###")[0]
    assert "BBB +20.0%" in one_day
    assert "AAA 5.0x" in md.split("### Volume spikes")[1]
    eight_k = md.split("### 8-K filings accepted after")[1].split("###")[0]
    assert "AAA: 2.02,9.01" in eight_k and "BBB" not in eight_k  # BBB's was before the close
    earn = md.split("### Earnings-related filings")[1]
    assert "AAA: 8-K item 2.02" in earn and "BBB: 10-Q" in earn
    assert "CCC" not in eight_k and "CCC" not in earn  # known_at after as_of: invisible
    assert "book fast" in md


def test_events_never_show_a_filing_known_after_as_of(settings: Settings) -> None:
    _event_store(settings)
    # as of the 9th the 10th's filings and bars are all in the future
    md = _pack(settings, "fast", "2026-12-09")
    assert "AAA: 2.02" not in md and "BBB: 10-Q" not in md and "BBB +20.0%" not in md


def test_a_split_is_not_a_volume_spike(settings: Settings, tmp_path: Path) -> None:
    """BBB splits 3:1 on its last (39th) session, known at 23:30 that day: its 39th session
    trades 8000000 shares against a 1500000 median, raw 16.0x over the sessions before it, but
    restated to their 500000 pre-split shares it is 5.3x. A split known later than the pack's
    as-of time never restates it: at 23:00 the raw 16.0x is the answer."""
    _store_with_bars(settings, ["BBB"], days=57)
    import duckdb

    def split(known: datetime) -> None:
        with duckdb.connect(settings.store.path) as conn:
            conn.execute(
                "INSERT INTO corporate_actions (security_id, action_type, ex_date, "
                "ratio_or_amount, announced_at, known_at, ingested_at, source, provenance, "
                "cancelled) VALUES ('BBB', 'split', '2026-12-31', 3.0, ?, ?, ?, 'x', 'action', "
                "false)",
                [known, known, known],
            )

    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "UPDATE prices_daily SET volume = 1500000, close = 20 WHERE security_id = 'BBB'"
        )
        conn.execute(
            "UPDATE prices_daily SET volume = 500000 WHERE security_id = 'BBB' "
            "AND session < '2026-12-31'"
        )
        conn.execute(
            "UPDATE prices_daily SET volume = 8000000, known_at = '2026-12-31 21:30:00+00', "
            "ingested_at = '2026-12-31 22:30:00+00' WHERE security_id = 'BBB' "
            "AND session = '2026-12-31'"
        )
    split(datetime(2026, 12, 31, 23, 30, tzinfo=UTC))
    from tradepartner.picks import pack_cmd

    def spikes_at(day: date, at: datetime) -> str:
        with duckdb.connect(settings.store.path) as conn:
            pack_cmd._write_pack(
                conn,
                settings,
                PicksConfig().select("fast"),
                day,
                at,
                tmp_path / "pack.csv",
                lambda _: None,
            )
        return (tmp_path / "pack.md").read_text().split("### Volume spikes")[1].splitlines()[1]

    assert spikes_at(date(2026, 12, 31), datetime(2026, 12, 31, 23, 30, tzinfo=UTC)) == "BBB 5.3x"
    # after the 30th's close, the 31st's bar and the split are both in the future
    assert spikes_at(date(2026, 12, 30), datetime(2026, 12, 30, 23, 30, tzinfo=UTC)) == "none"
    # as of a time after the 31st but before the split is known, the bar is in the data but
    # the split is not: no restatement, so the raw 16x shows instead
    assert spikes_at(date(2026, 12, 31), datetime(2026, 12, 31, 23, 0, tzinfo=UTC)) == "BBB 16.0x"


def test_the_slow_pack_has_no_event_section(settings: Settings) -> None:
    _event_store(settings)
    assert "## Events as of" not in _pack(settings, "slow")


def test_the_fast_pack_says_when_there_are_no_filings(settings: Settings) -> None:
    _store_with_bars(settings, ["AAA"], days=36)
    md = _pack(settings, "fast")
    assert "filing_events table holds no rows" in md and "no filing rows stored" in md


def test_holdings_show_a_short_with_its_sign() -> None:
    from tradepartner.picks.pack import holdings

    lists = [lst(FRI, ("AAA", 0.05), ("BBB", -0.05))]
    h = holdings(
        lists,
        {FRI: MON},
        {"AAA": {MON: 10.0}, "BBB": {MON: 10.0}},
        {"AAA": {MON: 10.0, date(2026, 12, 8): 11.0}, "BBB": {MON: 10.0, date(2026, 12, 8): 11.0}},
        date(2026, 12, 8),
    )
    got = {x.ticker: (x.short, round(x.ret, 4)) for x in h}
    assert got == {"AAA": (False, 0.1), "BBB": (True, -0.1)}


def test_the_wrapper_refuses_a_notional_buy_on_a_short_or_a_short_open_on_a_long() -> None:
    from tradepartner.adapters.broker import OrderRequest, PositionIntent
    from tradepartner.execution.wrapper import SuppliedOrderError, submit_supplied_orders

    b = _short_broker()
    buy = OrderRequest("b1", "AAA", Side.BUY, notional=500.0)
    with pytest.raises(SuppliedOrderError, match="must be a cover"):
        submit_supplied_orders(
            b, [buy], positions={"AAA": -10.0}, max_orders=5, quantity_decimals=9, allow_short=True
        )
    short = OrderRequest(
        "s1", "AAA", Side.SELL, quantity=5.0, position_intent=PositionIntent.SELL_TO_OPEN
    )
    with pytest.raises(SuppliedOrderError, match="not allowed"):
        submit_supplied_orders(
            b, [short], positions={"AAA": 10.0}, max_orders=5, quantity_decimals=9, allow_short=True
        )


@pytest.mark.parametrize("name", ["PICKS_BOOK_ID", "PICKS_MAX_NAMES", "PICKS_WEEKS"])
def test_removed_env_keys_are_refused_with_the_replacement(
    name: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks.rules import Refused

    monkeypatch.setenv(name, "1")
    with pytest.raises(Refused, match="PICKS_BOOKS"):
        PicksConfig()


def test_fast_costs_15_bp_and_slow_10() -> None:
    assert fast_cfg().book_cost_bp == 15.0 and PicksConfig().book_cost_bp == 10.0


def test_a_filing_correction_row_is_not_a_recent_earnings_filing(settings: Settings) -> None:
    import duckdb

    _event_store(settings)
    old, new = datetime(2026, 11, 20, 12, tzinfo=UTC), datetime(2026, 12, 10, 12, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO filing_index (cik, accession, form, company_name, filed_on, accepted_at, "
            "listed_on, known_at, ingested_at, source, provenance) VALUES ('0001', 'old-10q', "
            "'10-Q', 'x', '2026-11-20', ?, '2026-11-20', ?, ?, 'x', 'filing')",
            [old, new, new],
        )  # an old filing re-stamped (a correction) inside the window
    earn = _pack(settings, "fast").split("### Earnings-related filings")[1]
    line = next(x for x in earn.splitlines() if x.startswith("- AAA:"))
    assert "10-Q" not in line


# --- Greptile round (PR #3767 inline findings) ---


def _run_app(settings: Settings, broker: FakeBroker, clock=lambda: NOW):  # type: ignore[no-untyped-def]
    from tradepartner import cli

    return cli.make_app(settings=lambda: settings, clock=clock, broker=lambda s, c, b: broker)


def _paper_broker(**kw):  # type: ignore[no-untyped-def]
    return FakeBroker(
        clock=lambda: NOW,
        price_of=kw.pop("price_of", lambda s: 50.0),
        auto_fill=kw.pop("auto_fill", False),
        assets=kw.pop("assets", FakeBroker.active_assets("AAA", "BBB")),
        paper=True,
        **kw,
    )


def test_run_honours_the_configured_risk_limits(tmp_path: Path) -> None:
    from typer.testing import CliRunner

    st = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "s.duckdb")},
        risk={"max_position_weight": 0.02, "max_orders_per_run": 1},
    )
    _store_with_bars(st, ["AAA", "BBB"])
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    app = _run_app(st, _paper_broker())
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f)])
    assert res.exit_code == 1 and "over cap 0.02" in res.output, res.output
    st2 = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "s.duckdb")},
        risk={"max_orders_per_run": 1},
    )
    f.write_text(listing("AAA,0.05,x", "BBB,0.05,y"))
    res = CliRunner().invoke(_run_app(st2, _paper_broker()), ["picks", "run", "--file", str(f)])
    assert res.exit_code == 1 and "max_orders_per_run" in res.output, res.output


def test_a_split_before_the_open_refuses_the_list(settings: Settings, tmp_path: Path) -> None:
    import duckdb
    from typer.testing import CliRunner

    _store_with_bars(settings, ["AAA"])
    known = datetime(2026, 12, 4, 12, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', 'split', '2026-12-07', 2, ?, ?, 'x', 'action')",
            [known, known],
        )
    # the broker may or may not have applied the split yet: a held quantity cannot be trusted
    broker = _paper_broker(price_of=lambda s: 25.0, auto_fill=True)
    seed = OrderRequest("seed", "AAA", Side.BUY, quantity=200.0)
    broker.submit(seed)
    record.note_opened(tmp_path / "data" / "picks", "daily", "AAA", NOW)
    reconcile.note_sent(tmp_path / "data" / "picks", "slow", seed, NOW)
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    res = CliRunner().invoke(_run_app(settings, broker), ["picks", "run", "--file", str(f)])
    assert res.exit_code == 1 and "split" in res.output, res.output
    assert "would" not in res.output


def test_a_name_that_cannot_take_a_notional_order_refuses_the_whole_list() -> None:
    whole = Asset(tradable=True, fractionable=False, status="active", cusip=None)
    problems = check(listing("AAA,0.05,x"), {"AAA": good(asset=whole)})
    assert any("fractionable" in p for p in problems)


def test_orders_stop_when_the_session_opens_mid_batch(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    broker = _paper_broker()
    picks = parse_pick_file(listing("AAA,0.05,x", "BBB,0.05,y"))
    orders = plan_orders(
        picks, {}, {"AAA": 50.0, "BBB": 50.0}, 100_000.0, 100_000.0, RISK, CFG, 9, MON
    )
    opened = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    reads = iter([NOW, opened, opened])
    with pytest.raises(Refused, match="opened"):
        send_orders(
            broker, orders, tmp_path, NOW, "daily", dry_run=False, run_id="t",
            positions={}, max_orders=5,
            clock=lambda: next(reads), stop_at=opened,
        )  # fmt: skip
    assert len(broker.open_orders()) == 1  # the first went before the open; the rest did not


def test_the_control_universe_is_as_of_each_weeks_own_decision_time(settings: Settings) -> None:
    import duckdb

    from tradepartner.picks.commands import control_universes
    from tradepartner.picks.score import Rebalance

    _store_with_bars(settings, ["AAA", "BBB"])
    late = datetime(2026, 12, 20, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        # BBB's bars were all learned late (a backfill): invisible at the list's decision time
        conn.execute(
            "UPDATE prices_daily SET known_at = ?, ingested_at = ? WHERE security_id = 'BBB'",
            [late, late],
        )
        lists = [parse_pick_file(listing("AAA,0.05,x"))]
        lists[0] = replace_known(lists[0], NOW)
        plan = [Rebalance(MON, {"AAA": 0.05})]
        out = control_universes(conn, lists, plan, CFG)
    assert out[MON] == ["AAA"]


def replace_known(picks, known_at):  # type: ignore[no-untyped-def]
    import dataclasses

    return dataclasses.replace(picks, known_at=known_at)


def test_a_name_listed_after_the_book_started_is_scored(settings: Settings) -> None:
    import duckdb

    from tradepartner.picks.commands import load_series

    _store_with_bars(settings, ["AAA"], days=36)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute("UPDATE listings SET valid_from = '2026-12-01' WHERE security_id = 'AAA'")
        late = datetime(2026, 12, 9, tzinfo=UTC)
        got = load_series(
            conn, ["AAA"], date(2026, 11, 6), late, resolve_on={"AAA": date(2026, 12, 8)}
        )
        none = load_series(conn, ["AAA"], date(2026, 11, 6), late)
    assert "AAA" in got.closes and "AAA" not in none.closes


def test_a_missing_open_never_trades_at_a_stale_close() -> None:
    d = D
    opens = {"A": {d[0]: 100.0}, "B": {d[0]: 100.0, d[2]: 100.0}}
    closes = {"A": {d[0]: 100.0}, "B": {d[0]: 100.0, d[1]: 100.0, d[2]: 100.0}}
    m = Market(opens, closes, {}, {}, {})
    plan = [Rebalance(d[0], {"A": 0.5, "B": 0.5}), Rebalance(d[2], {"B": 1.0})]
    out = simulate(plan, m, d[:3], 1000.0, 0.0)
    # A has no open on d[2]: it is kept (not sold at the stale close), and flagged
    assert out.no_open == {"A": 1}
    assert out.equity[d[2]] == pytest.approx(1000.0)


def test_a_full_rotation_never_borrows_cash() -> None:
    d = D
    flat = dict.fromkeys(d[:3], 100.0)
    m = Market({"A": flat, "B": flat}, {"A": flat, "B": flat}, {}, {}, {})
    plan = [Rebalance(d[0], {"A": 1.0}), Rebalance(d[1], {"B": 1.0})]
    out = simulate(plan, m, d[:3], 100_000.0, 10.0)
    # all value is in B at the end, none borrowed: equity is below start by the two-sided cost
    assert out.equity[d[1]] <= 100_000.0 and out.equity[d[1]] > 99_000.0
    assert out.min_cash >= -1e-6


def test_a_kept_holding_without_an_open_does_not_make_the_book_borrow() -> None:
    d = D
    opens = {"A": {d[0]: 100.0}, "B": {d[0]: 100.0, d[2]: 100.0}}
    closes = {"A": {d[0]: 100.0, d[1]: 100.0, d[2]: 100.0}, "B": dict.fromkeys(d[:3], 100.0)}
    m = Market(opens, closes, {}, {}, {})
    plan = [Rebalance(d[0], {"A": 1.0}), Rebalance(d[2], {"B": 1.0})]
    out = simulate(plan, m, d[:3], 1000.0, 0.0)
    assert out.no_open == {"A": 1}
    assert out.min_cash >= -1e-6  # B gets only what A's kept value leaves, not a full book
    assert out.equity[d[2]] == pytest.approx(1000.0)


# ---- the Greptile fixes, held per book and for shorts ----


def test_whole_share_shorts_skip_the_fractionable_refusal_but_notional_buys_do_not() -> None:
    whole_short = Asset(True, False, "active", None, shortable=True, easy_to_borrow=True)
    text = listing("AAA,0.05,up", "BBB,-0.05,down")
    ok = {"AAA": good(), "BBB": short_facts(asset=whole_short)}
    assert check_fast(text, ok) == []
    bad = {**ok, "AAA": good(asset=Asset(True, False, "active", None))}
    assert any("AAA" in p and "fractionable" in p for p in check_fast(text, bad))


def test_a_pending_split_refuses_a_fast_list_too(settings: Settings, tmp_path: Path) -> None:
    import duckdb
    from typer.testing import CliRunner

    _store_with_bars(settings, ["AAA"])
    known = datetime(2026, 12, 4, 12, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
            "known_at, ingested_at, source, provenance) "
            "VALUES ('AAA', 'split', '2026-12-07', 2, ?, ?, 'x', 'action')",
            [known, known],
        )
    broker = _paper_broker(price_of=lambda s: 25.0, auto_fill=True)
    seed = OrderRequest("seed", "AAA", Side.BUY, quantity=200.0)
    broker.submit(seed)
    record.note_opened(tmp_path / "data" / "picks" / "fast", "main", "AAA", NOW)
    reconcile.note_sent(tmp_path / "data" / "picks" / "fast", "fast", seed, NOW)
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    res = CliRunner().invoke(
        _run_app(settings, broker), ["picks", "run", "--file", str(f), "--book", "fast"]
    )
    assert res.exit_code == 1 and "split" in res.output, res.output


def test_fast_orders_stop_when_the_session_opens_mid_batch(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    broker = FakeBroker(
        clock=lambda: NOW, price_of=lambda s: 50.0, auto_fill=False, paper=True,
        assets={"AAA": SHORT_OK, "BBB": SHORT_OK},
    )  # fmt: skip
    orders = plan_orders(
        parse_pick_file(listing("AAA,-0.05,x", "BBB,-0.05,y")), {}, {"AAA": 50.0, "BBB": 50.0},
        100_000.0, 100_000.0, RISK, fast_cfg(), 9, MON,
    )  # fmt: skip
    opened = datetime(2026, 12, 7, 14, 30, tzinfo=UTC)
    reads = iter([NOW, opened, opened])
    with pytest.raises(Refused, match="opened"):
        send_orders(
            broker, orders, tmp_path, NOW, "main", dry_run=False, run_id="t",
            positions={}, max_orders=5,
            allow_short=True, clock=lambda: next(reads), stop_at=opened,
        )  # fmt: skip
    assert len(broker.open_orders()) == 1


def test_the_control_cutoff_works_for_daily_lists(settings: Settings) -> None:
    import dataclasses

    import duckdb

    from tradepartner.picks.commands import control_universes

    _store_with_bars(settings, ["AAA", "BBB"])
    late = datetime(2026, 12, 20, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "UPDATE prices_daily SET known_at = ?, ingested_at = ? WHERE security_id = 'BBB'",
            [late, late],
        )
        first = dataclasses.replace(parse_pick_file(listing("AAA,0.05,x")), known_at=NOW)
        plan = [Rebalance(MON, {"AAA": 0.05})]
        out = control_universes(conn, [first], plan, fast_cfg())
    assert out[MON] == ["AAA"]


def test_a_short_with_a_missing_open_is_kept_and_flagged() -> None:
    m = Market(
        {"A": {D[0]: 100.0}},
        {"A": {D[0]: 100.0, D[1]: 100.0}},
        {"A": {}},
        {"A": {}},
        {},
    )
    out = simulate(
        [Rebalance(D[0], {"A": -0.5}), Rebalance(D[1], {"A": 0.0})], m, D[:2], 1000.0, 0.0
    )
    assert (
        out.no_open == {"A": 1} and out.net[D[1]] < 0
    )  # still short, never closed at a stale price
    assert out.min_cash >= -1e-6


def test_a_kept_short_without_an_open_still_uses_up_gross_room() -> None:
    m = Market(
        {"A": {D[0]: 100.0}, "B": {D[0]: 100.0, D[1]: 100.0}},
        {"A": {D[0]: 100.0, D[1]: 100.0}, "B": {D[0]: 100.0, D[1]: 100.0}},
        {"A": {}, "B": {}},
        {"A": {}, "B": {}},
        {},
    )
    plan = [Rebalance(D[0], {"A": -0.5}), Rebalance(D[1], {"A": -0.5, "B": 1.0})]
    out = simulate(plan, m, D[:2], 1000.0, 0.0)
    assert out.gross[D[1]] <= 1.0 + 1e-9


def test_folder_aliases_are_not_separate_books() -> None:
    from pydantic import ValidationError

    from tradepartner.picks.rules import BookProfile

    def book(account: str, sub: str) -> BookProfile:
        return BookProfile(account=account, cadence="daily", max_names=5, max_lists=5, subdir=sub)

    for a, b in (("", "."), ("a", "a/"), ("a", "./a"), ("a/b", "a/../a/b")):
        with pytest.raises(ValidationError, match="records folder"):
            PicksConfig(books={"x": book("daily", a), "y": book("main", b)}, book="x")


def test_an_aged_short_can_be_covered_though_it_is_no_longer_easy_to_borrow() -> None:
    text = listing("AAA,0.05,up", "BBB,-0.05,down")
    facts = {"AAA": good(), "BBB": short_facts(store=False)}
    assert any("store" in p for p in check_fast(text, facts))
    assert check_fast(text, facts, aged=frozenset({"BBB"})) == []


def test_the_net_limit_is_checked_on_what_the_book_will_hold_after_aging() -> None:
    longs = [f"L{i}" for i in range(7)]
    shorts = [f"S{i}" for i in range(7)]
    facts = {**{n: good() for n in longs}, **{n: short_facts() for n in shorts}}
    text = listing(*(f"{n},0.05,x" for n in longs), *(f"{n},-0.05,x" for n in shorts))
    assert check_fast(text, facts) == []  # net zero as listed
    got = check_fast(text, facts, aged=frozenset(longs))  # the longs age out: net -0.35
    assert any("net exposure" in p and "under" in p for p in got)


def test_the_report_does_not_draw_control_shorts_without_a_borrow_snapshot(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from typer.testing import CliRunner

    from tradepartner import cli

    monkeypatch.setenv("PICKS_CONTROL_DRAWS", "3")
    _store_with_bars(settings, ["AAA", "BBB", "SPY", "QQQ"], days=36)
    # the borrow snapshot is first stored after the list's decision time
    _borrow(settings, [("BBB", True, True), ("AAA", False, False)])
    fast = tmp_path / "data" / "picks" / "fast"
    early = datetime(2026, 11, 30, 12, tzinfo=UTC)
    record.store_list(
        fast, parse_pick_file(listing("AAA,0.05,x", "BBB,-0.05,y")), early, 130, weekly=False
    )
    app = cli.make_app(
        settings=lambda: settings, clock=lambda: datetime(2026, 12, 14, 12, tzinfo=UTC)
    )
    out = CliRunner().invoke(app, ["picks", "report", "--book", "fast"])
    assert out.exit_code == 0, out.output
    assert "no borrow snapshot" in out.output and "random control (" not in out.output


def test_a_flip_is_not_counted_in_net_and_a_short_obeys_the_risk_caps() -> None:
    from tradepartner.picks.rules import plan_orders

    names = [f"S{i}" for i in range(7)]
    facts = {**{n: short_facts() for n in names}, "BBB": good()}
    text = listing(*(f"{n},-0.05,x" for n in names), "BBB,0.05,up")  # net -0.30 as listed
    assert check_fast(text, facts) == []
    # BBB is held short: the long only closes it, so the book is -0.35 after
    got = check_fast(text, facts, positions={"BBB": -10.0})
    assert any("net exposure" in p and "under" in p for p in got)
    tight = RiskConfig.model_validate({**RISK.model_dump(), "max_short_weight": 0.03})
    got = validate(
        parse_pick_file(listing("S0,-0.05,x")), {"S0": short_facts()}, fast_cfg(), tight,
        order_session=MON,
    )  # fmt: skip
    assert any("max_short_weight" in p for p in got)
    poor = RiskConfig.model_validate({**RISK.model_dump(), "min_short_equity": 1e9})
    with pytest.raises(ValueError, match="min_short_equity"):
        plan_orders(
            parse_pick_file(listing("S0,-0.05,x")), {}, {"S0": 50.0}, 100_000.0, 100_000.0,
            poor, fast_cfg(), 0, MON,
        )  # fmt: skip


def test_a_records_folder_cannot_leave_the_picks_folder() -> None:
    from pydantic import ValidationError

    from tradepartner.picks.rules import BookProfile

    for sub in ("/tmp/x", "../x", ".."):
        bad = BookProfile(account="daily", cadence="daily", max_names=5, max_lists=5, subdir=sub)
        with pytest.raises(ValidationError, match="inside the picks folder"):
            PicksConfig(books={"x": bad}, book="x")


def test_picks_run_refuses_missing_paper_keys_in_one_line_naming_the_variables(
    tmp_path: Path,
) -> None:
    """A pick book with no paper key pair prints one refusal line naming the two variables
    to set, never a value, instead of a raw `AlpacaPaperCredentialsError` traceback (#3843).
    The real `build_broker` is used: with no pair it refuses before any client is built."""
    from typer.testing import CliRunner

    from tradepartner import cli
    from tradepartner.execution.brokers import build_broker

    settings = Settings(_env_file=None, store={"path": str(tmp_path / "s.duckdb")})
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=build_broker)
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--book", "control"])
    assert res.exit_code == 1, res.output
    assert res.output.count("\n") == 1  # one refusal line, no traceback
    assert "ALPACA_PAPER_BOOKS__CONTROL__API_KEY" in res.output
    assert "ALPACA_PAPER_BOOKS__CONTROL__API_SECRET" in res.output
    assert "must be set" in res.output  # the adapter's own cause, not a generic line
    assert "Traceback" not in res.output
    assert not isinstance(res.exception, AlpacaPaperCredentialsError)


def test_the_picks_refusal_matches_the_real_credentials_error_by_name(tmp_path: Path) -> None:
    """The refusal recognises `AlpacaPaperCredentialsError` by name (the execution boundary
    keeps `picks.commands` from importing the adapter), so the name it matches is pinned to
    the class `build_broker` really raises: a rename that brings the traceback back fails here."""
    from tradepartner.execution.brokers import build_broker

    settings = Settings(_env_file=None, store={"path": str(tmp_path / "s.duckdb")})
    with pytest.raises(AlpacaPaperCredentialsError) as raised:
        build_broker(settings, lambda: NOW, "control")
    assert type(raised.value).__name__ == "AlpacaPaperCredentialsError"


def test_picks_run_refusal_says_when_a_paper_pair_is_shared(tmp_path: Path) -> None:
    """A book whose paper key repeats another pair's is refused in one line that names the
    variables and the clash (the adapter's own cause), never a value, with no traceback."""
    from typer.testing import CliRunner

    from tradepartner import cli
    from tradepartner.execution.brokers import build_broker

    key, secret = "PKSHARED3843KEYABCD", "SKSHARED3843SECRETABCD"  # gitleaks:allow
    settings = Settings(
        _env_file=None,
        store={"path": str(tmp_path / "s.duckdb")},
        alpaca_paper_api_key=key,
        alpaca_paper_api_secret=secret,
        alpaca_paper_books={"control": {"api_key": key, "api_secret": secret}},
    )
    f = tmp_path / "list.txt"
    f.write_text(listing("AAA,0.05,x"))
    app = cli.make_app(settings=lambda: settings, clock=lambda: NOW, broker=build_broker)
    res = CliRunner().invoke(app, ["picks", "run", "--file", str(f), "--book", "control"])
    assert res.exit_code == 1, res.output
    assert res.output.count("\n") == 1  # one refusal line
    assert "ALPACA_PAPER_BOOKS__CONTROL__API_KEY" in res.output
    assert "repeat a value" in res.output  # the real cause: a credential-isolation break
    assert key not in res.output and secret not in res.output


def test_pack_prints_period_days_beside_each_figure(settings: Settings, tmp_path: Path) -> None:
    import csv

    import duckdb
    from typer.testing import CliRunner

    from tradepartner import cli

    _pack_store(settings)
    early = datetime(2026, 11, 1, tzinfo=UTC)
    with duckdb.connect(settings.store.path) as conn:
        conn.execute(
            "INSERT INTO statement_facts VALUES ('0001', 'net_income', 'NetIncomeLoss', "
            "'2026-01-01', '2026-09-30', 272, 5.0, 'USD', '10-Q', 'acc-ni', 'reported', FALSE, "
            "?, ?, 'x', 'filing')",
            [early, early],
        )
        conn.execute(
            "INSERT INTO statement_facts VALUES ('0001', 'total_assets', 'Assets', "
            "NULL, '2026-09-30', 0, 9.0, 'USD', '10-Q', 'acc-ta', 'reported', FALSE, "
            "?, ?, 'x', 'filing')",
            [early, early],
        )
        conn.execute(  # the store's name for equity is book_equity (#3942)
            "INSERT INTO statement_facts VALUES ('0001', 'book_equity', 'StockholdersEquity', "
            "NULL, '2026-09-30', 0, 4.0, 'USD', '10-Q', 'acc-be', 'reported', FALSE, "
            "?, ?, 'x', 'filing')",
            [early, early],
        )
    record.store_list(
        tmp_path / "data" / "picks", parse_pick_file(listing("AAA,0.05,why")), NOW, 26
    )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: now)
    out = tmp_path / "pack.csv"
    res = CliRunner().invoke(app, ["picks", "pack", "--as-of", "2026-12-08", "--out", str(out)])
    assert res.exit_code == 0, res.output
    reader = csv.DictReader(out.open())
    row = next(reader)
    assert reader.fieldnames is not None
    for n in ("revenue", "net_income", "gross_profit"):
        for basis in ("quarter", "ttm", "annual"):
            assert f"{n}_{basis}_period_days" in reader.fieldnames
        assert f"{n}_instant" not in reader.fieldnames
    for n in ("total_assets", "book_equity"):
        assert f"{n}_instant_period_days" in reader.fieldnames
        assert f"{n}_quarter" not in reader.fieldnames
    assert row["revenue_quarter_period_days"] == "90"
    # nine months with no earlier figure of that year: no quarter, and it says why
    assert row["net_income_quarter"] == "" and row["net_income_quarter_period_days"] == ""
    assert row["net_income_quarter_reason"].startswith("no earlier figure of the fiscal year")
    assert row["total_assets_instant"] == "9.0" and row["total_assets_instant_period_days"] == "0"
    assert row["book_equity_instant"] == "4.0" and row["book_equity_instant_period_days"] == "0"
    assert "total_equity_instant" not in reader.fieldnames
    cols = out.with_suffix(".columns.md").read_text()  # the meanings live in the columns file
    assert "- revenue_ttm — revenue, sum of the latest four abutting quarters" in cols


def test_pack_prints_quarter_and_ttm_from_year_to_date_figures_known_by_the_day(
    settings: Settings, tmp_path: Path
) -> None:
    """Q2-Q4 come from year-to-date figures; a 10-K known after the as-of day is unused."""
    import csv

    import duckdb
    from typer.testing import CliRunner

    from tradepartner import cli

    _pack_store(settings)  # also stores revenue 2026-07-01..09-30 (111) and a later 10-K
    early = datetime(2026, 11, 1, tzinfo=UTC)
    late = datetime(2026, 12, 10, tzinfo=UTC)  # after the as-of day
    rows = [  # (start, end, days, value, known)
        ("2025-07-01", "2025-09-30", 91, 80.0, early),  # last year's Q3 and Q4: reported
        ("2025-10-01", "2025-12-31", 91, 100.0, early),
        ("2026-01-01", "2026-03-31", 89, 90.0, early),
        ("2026-01-01", "2026-06-30", 180, 190.0, early),  # Q2 = 100
        ("2026-01-01", "2026-12-31", 364, 500.0, late),  # the 10-K, not yet known
    ]
    with duckdb.connect(settings.store.path) as conn:
        for start, end, days, value, known in rows:
            conn.execute(
                "INSERT INTO statement_facts VALUES ('0001', 'gross_profit', 'GrossProfit', "
                "?, ?, ?, ?, 'USD', '10-Q', ?, 'reported', FALSE, ?, ?, 'x', 'filing')",
                [start, end, days, value, f"gp-{end}-{days}", known, known],
            )
    record.store_list(
        tmp_path / "data" / "picks", parse_pick_file(listing("AAA,0.05,why")), NOW, 26
    )
    now = datetime(2026, 12, 12, 12, 0, tzinfo=UTC)
    app = cli.make_app(settings=lambda: settings, clock=lambda: now)
    out = tmp_path / "pack.csv"
    res = CliRunner().invoke(app, ["picks", "pack", "--as-of", "2026-12-08", "--out", str(out)])
    assert res.exit_code == 0, res.output
    row = next(csv.DictReader(out.open()))
    assert float(row["gross_profit_quarter"]) == 100.0  # H1 190 less Q1 90
    assert row["gross_profit_quarter_period_end"] == "2026-06-30"
    assert row["gross_profit_quarter_period_days"] == "90"
    assert float(row["gross_profit_ttm"]) == 80.0 + 100.0 + 90.0 + 100.0
    assert row["gross_profit_ttm_period_end"] == "2026-06-30"
    assert row["gross_profit_ttm_period_days"] == "364" and row["gross_profit_ttm_reason"] == ""
    assert row["gross_profit_annual"] == "" and "500.0" not in out.read_text()


def _register(settings: Settings) -> Path:
    from tradepartner.discovery import records

    path = records.findings_path(settings.store.path)
    for text, kind in (("LEADSTMT", "effect"), ("NULLSTMT", "null")):
        records.append_finding(
            path,
            {
                "known_at": datetime(2026, 12, 1, tzinfo=UTC).isoformat(),
                "question_id": "q-1",
                "look_ids": [],
                "kind": kind,
                "target": "return",
                "engine": "campaign",
                "statement": text,
                "looks_in_question": 1,
                "looks_total": 1,
            },
        )
    return path


def test_the_memory_section_is_off_by_default_and_changes_nothing(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off, the pack is byte-identical to one built without the feature; on, the only
    difference is the section (everything else, in order, is the same bytes)."""
    from tradepartner.discovery import memory

    _store_with_bars(settings, ["AAA"], days=36)
    _register(settings)
    base = Path(settings.store.path).parent / "data" / "picks"
    off = _pack(settings, "slow")
    assert memory.HEADER not in off and "LEADSTMT" not in off
    assert not (base / "pack-2026-12-10.memory.md").exists()
    monkeypatch.setenv("PICKS_MEMORY_SECTION", "true")
    on = _pack(settings, "slow")
    section = (base / "pack-2026-12-10.memory.md").read_text()
    assert section.startswith(memory.HEADER) and "LEADSTMT" in on and "NULLSTMT" not in on
    assert on.replace("\n" + section, "", 1) == off  # the section is the only added text
    from tradepartner.picks.archive import sha256_file

    assert sha256_file(base / "pack-2026-12-10.memory.md") == memory.section_sha256(section)
    monkeypatch.delenv("PICKS_MEMORY_SECTION")
    assert _pack(settings, "slow") == off
    assert not (base / "pack-2026-12-10.memory.md").exists()  # stale file removed


def test_the_memory_section_with_no_register_is_an_empty_section(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    _store_with_bars(settings, ["AAA"], days=36)
    monkeypatch.setenv("PICKS_MEMORY_SECTION", "true")
    assert "No current findings are recorded." in _pack(settings, "slow")


def test_a_broken_register_refuses_the_pack_when_the_section_is_on(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from tradepartner.picks.rules import Refused

    _store_with_bars(settings, ["AAA"], days=36)
    path = _register(settings)
    path.write_text(path.read_text().replace("LEADSTMT", "EDITED"))
    monkeypatch.setenv("PICKS_MEMORY_SECTION", "true")
    with pytest.raises(Refused, match="findings register is refused"):
        _pack(settings, "slow")
    monkeypatch.delenv("PICKS_MEMORY_SECTION")
    _pack(settings, "slow")  # off: the register is never read


def test_a_held_name_without_bars_still_appears_in_the_pack_holdings() -> None:
    from tradepartner.picks.pack import holdings, summary

    lists = [lst(FRI, ("AAA", 0.05), ("NTSK", 0.05))]
    h = holdings(
        lists,
        {FRI: MON},
        {"AAA": {MON: 10.0}},
        {"AAA": {MON: 10.0}},
        date(2026, 12, 8),
    )
    assert {x.ticker for x in h} == {"AAA", "NTSK"}
    ntsk = next(x for x in h if x.ticker == "NTSK")
    assert ntsk.entry_price is None and ntsk.last_price is None and ntsk.ret is None
    md = summary(
        as_of=date(2026, 12, 8), n_universe=1, price_session=None, edgar_known_at=None,
        facts_known_at=None, coverage={}, missing_facts=[], held=h, sources=[], tbill=None,
        book="fast", events="", screens="",
    )  # fmt: skip
    row = next(x for x in md.splitlines() if x.startswith("| NTSK"))
    assert row.count("price not yet available") == 3
    assert "\nnone\n" not in md


def test_a_missing_entry_bar_falls_back_to_the_recorded_fill() -> None:
    from tradepartner.picks.pack import holdings

    h = holdings(
        [lst(FRI, ("NTSK", 0.05))],
        {FRI: MON},
        {},
        {"NTSK": {MON: 12.0}},
        date(2026, 12, 8),
        fill_cost={"NTSK": 10.0},
    )
    # the fill is a raw price and the close adjusted: show the fill, compute no return
    assert h[0].entry_price == 10.0 and h[0].ret is None


def test_pack_holdings_keep_a_name_with_no_bars_in_the_store(
    settings: Settings, tmp_path: Path
) -> None:
    import duckdb

    from tradepartner.picks import pack_cmd

    _store_with_bars(settings, ["AAA"], days=36)
    cfg = PicksConfig(data_dir="picks")
    record.store_list(tmp_path / "picks", parse_pick_file(listing("ZZZ,0.05,x")), NOW, 26)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        held, unknown = pack_cmd._holdings(
            conn, settings, cfg, date(2026, 12, 11), datetime(2026, 12, 12, tzinfo=UTC)
        )
    assert [(x.ticker, x.entry_price, x.last_price) for x in held] == [("ZZZ", None, None)]
    assert not held[0].filled  # no recorded fill: listed, not held
    assert not unknown  # no fills record at all is a known empty book, not an unreadable one


def test_a_listed_name_without_a_recorded_fill_is_not_shown_as_held() -> None:
    from tradepartner.picks.pack import holdings, summary

    lists = [lst(FRI, ("AAA", 0.05), ("NTSK", 0.05))]
    h = holdings(
        lists, {FRI: MON}, {}, {}, date(2026, 12, 8), fill_cost={"NTSK": 10.0}, filled={"NTSK": 5.0}
    )
    assert {x.ticker: x.filled for x in h} == {"AAA": False, "NTSK": True}
    md = summary(
        as_of=date(2026, 12, 8), n_universe=1, price_session=None, edgar_known_at=None,
        facts_known_at=None, coverage={}, missing_facts=[], held=h, sources=[], tbill=None,
        book="fast", events="", screens="",
    )  # fmt: skip
    held_part, _, listed_part = md.partition("## Listed, not yet filled")
    assert "| NTSK" in held_part and "AAA" not in held_part.split("## Current pick-book")[-1]
    assert "- AAA (long)" in listed_part and "NTSK" not in listed_part
    nothing = holdings(lists, {FRI: MON}, {}, {}, date(2026, 12, 8), filled={})
    md = summary(
        as_of=date(2026, 12, 8), n_universe=1, price_session=None, edgar_known_at=None,
        facts_known_at=None, coverage={}, missing_facts=[], held=nothing, sources=[], tbill=None,
        book="fast", events="", screens="",
    )  # fmt: skip
    assert "\nnone\n" in md and "- AAA (long)" in md


@pytest.mark.parametrize(
    "damage",
    [
        # not UTF-8
        b"\xff\xfe\x00garbage",
        # valid JSON but no price: the reader drops the row, so the pack must not read flat
        b'{"book": "slow", "client_order_id": "c1", "side": "buy", "quantity": 5, '
        b'"filled_at": "2026-12-04T21:00:00+00:00", '
        b'"known_at": "2026-12-04T21:00:00+00:00"}\n',
    ],
)
def test_a_damaged_fills_record_says_holdings_are_unknown(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch, damage: bytes
) -> None:
    _store_with_bars(settings, ["AAA"], days=36)
    directory = tmp_path / "data" / "picks"
    record.store_list(directory, parse_pick_file(listing("AAA,0.05,why")), NOW, 26)
    (directory / reconcile.FILLS).write_bytes(damage)
    monkeypatch.setenv("PICKS_DATA_DIR", "data/picks")
    md = _pack(settings, "slow")
    assert "fills record unreadable: holdings unknown" in md
    assert "## Listed, not yet filled" not in md


def test_a_missing_fills_record_lists_the_name_as_not_yet_filled(
    settings: Settings, tmp_path: Path
) -> None:
    _store_with_bars(settings, ["AAA"], days=36)
    directory = tmp_path / "data" / "picks"
    record.store_list(directory, parse_pick_file(listing("AAA,0.05,why")), NOW, 26)
    md = _pack(settings, "slow")
    assert "fills record unreadable" not in md
    head = "## Listed, not yet filled (not held: no recorded fill)"
    assert "- AAA (long): why" in md.split(head)[1]


def test_a_fill_on_the_other_side_does_not_count_as_held() -> None:
    from tradepartner.picks.pack import holdings

    lists = [lst(FRI, ("AAA", -0.05), ("BBB", 0.05))]
    h = holdings(lists, {FRI: MON}, {}, {}, date(2026, 12, 8), filled={"AAA": 5.0, "BBB": 5.0})
    assert {x.ticker: x.filled for x in h} == {"AAA": False, "BBB": True}


def test_the_whole_pack_md_is_byte_identical_with_the_memory_switch_off(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Off by default, off by explicit value and with a register present all give the same
    bytes, and `summary` with `memory=""` is the text it gave before the argument existed."""
    from tradepartner.picks.pack import summary

    _store_with_bars(settings, ["AAA"], days=36)
    _register(settings)
    default = _pack(settings, "slow")
    monkeypatch.setenv("PICKS_MEMORY_SECTION", "false")
    explicit = _pack(settings, "slow")
    assert explicit.encode() == default.encode()
    kw = {"as_of": date(2026, 12, 10), "n_universe": 1, "price_session": None,
          "edgar_known_at": None, "facts_known_at": None, "coverage": {"a": 1},
          "missing_facts": [], "held": []}  # fmt: skip
    assert summary(**kw, memory="").encode() == summary(**kw).encode()  # type: ignore[arg-type]
    assert "Research findings" not in summary(**kw)  # type: ignore[arg-type]
