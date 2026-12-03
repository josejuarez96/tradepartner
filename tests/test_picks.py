"""The pick book's rules, record and send path (spike, owner word 2026-12-02)."""

from __future__ import annotations

import ast
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import pytest

from tradepartner.adapters.broker import Asset, OrderRequest, Side
from tradepartner.adapters.fake_broker import FakeBroker
from tradepartner.config import RiskConfig, Settings
from tradepartner.picks import record
from tradepartner.picks.commands import send_orders
from tradepartner.picks.rules import (
    Facts,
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
        broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=5
    )
    second = send_orders(
        broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=5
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
        Fact,
        distance_from_high,
        holdings,
        latest_facts,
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
    old = Fact("revenue", 1.0, date(2026, 3, 31), 90, "10-Q", datetime(2026, 5, 1, tzinfo=UTC))
    new = Fact("revenue", 2.0, date(2026, 6, 30), 90, "10-Q", datetime(2026, 8, 1, tzinfo=UTC))
    assert latest_facts([old, new], datetime(2026, 12, 1, tzinfo=UTC))["revenue"].value == 2.0
    assert latest_facts([old, new], datetime(2026, 6, 1, tzinfo=UTC))["revenue"].value == 1.0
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
    assert float(row["revenue"]) == 111.0 and row["last_filing_form"] == "10-Q"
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
        held = pack_cmd._holdings(
            conn, settings, cfg, date(2026, 12, 11), datetime(2026, 12, 12, tzinfo=UTC)
        )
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
            broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=0
        )
    assert broker.open_orders() == []


def test_a_refused_batch_marks_nothing_opened(tmp_path: Path) -> None:
    from tradepartner.picks.rules import Refused

    broker, orders = _one_buy(tmp_path)
    with pytest.raises(Refused):
        send_orders(
            broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=0
        )
    assert record.opened_tickers(tmp_path, "daily") == set()
    send_orders(broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=5)
    assert record.opened_tickers(tmp_path, "daily") == {"AAA"}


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
    broker.submit(OrderRequest("seed", "AAA", Side.BUY, quantity=200.0))
    record.note_opened(tmp_path / "data" / "picks", "daily", "AAA", NOW)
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
            broker, orders, tmp_path, NOW, "daily", dry_run=False, positions={}, max_orders=5,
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
