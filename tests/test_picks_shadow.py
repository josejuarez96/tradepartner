"""Shadow management books: policies, point-in-time inputs, own files, the report (#3894)."""

from __future__ import annotations

import json
import sys
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import pytest
from typer.testing import CliRunner

from tradepartner import cli
from tradepartner.calendar import all_sessions
from tradepartner.config import Settings
from tradepartner.discovery import nightly as nt
from tradepartner.picks import commands, record, shadow, shadow_cmd
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import Pick, PickList, PicksConfig, Refused, parse_pick_file
from tradepartner.picks.score import Market, Rebalance, simulate

BOOK = "fast"


def _list(day: date, *picks: Pick) -> PickList:
    return PickList(
        list_date=day,
        picks=picks
        or (
            Pick("AAA", 0.5, "facts: x | sell: close below 9 | hold_days: 2"),
            Pick("BBB", 0.5, "facts: y | sell: close below 8 | hold_days: 2"),
        ),
        model="test",
        prompt_version="test",
        known_at=datetime.combine(day, datetime.min.time(), tzinfo=UTC) + timedelta(hours=22),
    )


def _flat(days: list[date], *names: str, price: float = 10.0) -> Market:
    return Market(
        {t: dict.fromkeys(days, price) for t in names},
        {t: dict.fromkeys(days, price) for t in names},
        {},
        {},
        {},
    )


# ---- pure policies ----------------------------------------------------------------------


def test_every_variant_enters_on_the_real_books_entry_session() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4, 7)]
    plans = shadow.build_plans([_list(date(2026, 12, 1))], {}, _flat(days, "AAA"), days, None)
    assert {name: plan[0].session for name, plan in plans.items()} == dict.fromkeys(
        shadow.VARIANTS, days[0]
    )
    assert dict(plans["equal"][0].weights) == {"AAA": 0.5, "BBB": 0.5}


def test_stated_exit_reads_only_the_previous_close() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4, 7)]
    market = _flat(days, "AAA", "BBB")
    market.closes["AAA"][days[1]] = 8.0  # type: ignore[index]
    plan = shadow.build_plans([_list(date(2026, 12, 1))], {}, market, days, None)
    stated = {r.session: dict(r.weights) for r in plan["stated_exit"]}
    assert days[1] not in stated  # the Dec 3 close cannot move the Dec 3 open
    assert stated[days[2]] == {"BBB": 0.5}  # closed at the next open


def test_no_look_ahead_a_later_close_never_changes_an_earlier_decision() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4, 7, 8)]
    listing = [_list(date(2026, 12, 1), Pick("AAA", 0.5, "sell: close below 9"))]
    before = shadow.build_plans(listing, {}, _flat(days, "AAA"), days, None)
    crash = _flat(days, "AAA")
    crash.closes["AAA"][days[3]] = 1.0  # type: ignore[index]  # Dec 7's close
    after = shadow.build_plans(listing, {}, crash, days, None)
    for name in shadow.VARIANTS:  # every open up to and including Dec 7's is unchanged
        assert [r for r in before[name] if r.session <= days[3]] == [
            r for r in after[name] if r.session <= days[3]
        ]
    assert after["stated_exit"][-1] == Rebalance(days[4], {})


def test_stated_condition_cannot_fire_on_a_close_before_entry() -> None:
    entry, following = date(2026, 12, 2), date(2026, 12, 3)
    listing = _list(date(2026, 12, 1))
    market = Market({}, {"AAA": {listing.list_date: 8.0, entry: 10.0}}, {}, {}, {})
    plan = shadow.build_plans([listing], {}, market, [entry, following], None)["stated_exit"]
    assert plan == [Rebalance(entry, {"AAA": 0.5, "BBB": 0.5})]


def test_a_split_since_the_list_leaves_the_price_clause_unchecked() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4)]
    market = _flat(days, "AAA", "BBB")
    market.closes["AAA"][days[1]] = 5.0  # type: ignore[index]  # a 2:1 split, not a fall
    market.splits["AAA"] = {days[1]: 2.0}  # type: ignore[index]
    plan = shadow.build_plans([_list(date(2026, 12, 1))], {}, market, days, None)
    assert plan["stated_exit"] == [Rebalance(days[0], {"AAA": 0.5, "BBB": 0.5})]


def test_fixed_hold_closes_at_the_stated_hold_and_stays_out_while_listed() -> None:
    days = [d for d in all_sessions() if date(2026, 12, 2) <= d <= date(2026, 12, 10)]
    first = _list(date(2026, 12, 1))
    second = _list(date(2026, 12, 4))  # names both again; entry Dec 7
    plan = shadow.build_plans([first, second], {}, _flat(days, "AAA", "BBB"), days, None)
    fixed = {r.session: dict(r.weights) for r in plan["fixed_hold"]}
    assert fixed[date(2026, 12, 2)] == {"AAA": 0.5, "BBB": 0.5}
    assert date(2026, 12, 3) not in fixed  # nothing changes at the Dec 3 open
    assert fixed[date(2026, 12, 4)] == {}  # held Dec 2 and Dec 3: two sessions
    assert fixed[date(2026, 12, 7)] == {}  # the next list does not buy them back
    assert dict(plan["equal"][-1].weights) == {"AAA": 0.5, "BBB": 0.5}


def test_stated_exit_stays_out_while_listed_and_a_dropped_name_is_forgotten() -> None:
    days = [d for d in all_sessions() if date(2026, 12, 2) <= d <= date(2026, 12, 14)]
    keep = "facts: x | sell: close below 9"
    first = _list(date(2026, 12, 1), Pick("AAA", 0.5, keep), Pick("BBB", 0.5, keep))
    second = _list(date(2026, 12, 4), Pick("AAA", 0.5, keep), Pick("BBB", 0.5, keep))
    third = _list(date(2026, 12, 8), Pick("BBB", 0.5, keep))
    fourth = _list(date(2026, 12, 10), Pick("AAA", 0.5, keep), Pick("BBB", 0.5, keep))
    market = _flat(days, "AAA", "BBB")
    market.closes["AAA"][date(2026, 12, 2)] = 8.0  # type: ignore[index]
    plan = shadow.build_plans([first, second, third, fourth], {}, market, days, None)
    stated = {r.session: dict(r.weights) for r in plan["stated_exit"]}
    assert stated[date(2026, 12, 3)] == {"BBB": 0.5}
    assert stated[date(2026, 12, 7)] == {"BBB": 0.5}  # still listed: still out
    assert stated[date(2026, 12, 11)] == {"AAA": 0.5, "BBB": 0.5}  # dropped, then a new entry


def test_an_unchecked_condition_keeps_the_real_rule() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4)]
    vague = _list(date(2026, 12, 1), Pick("AAA", 1.0, "facts: x | sell: on bad news"))
    plan = shadow.build_plans([vague], {}, _flat(days, "AAA", price=1.0), days, None)
    assert plan["stated_exit"] == plan["equal"] == plan["fixed_hold"]


def test_inverse_vol_uses_the_lists_own_risk_and_keeps_each_legs_gross() -> None:
    day = date(2026, 12, 2)
    listing = _list(
        date(2026, 12, 1),
        Pick("AAA", 0.3, "x"),
        Pick("BBB", 0.3, "x"),
        Pick("CCC", -0.2, "x"),
        Pick("DDD", -0.2, "x"),
    )
    risk = {listing.list_date: {"AAA": 0.1, "BBB": 0.2, "CCC": 0.1}}  # DDD has no vol
    plan = shadow.build_plans([listing], risk, Market({}, {}, {}, {}, {}), [day], None)
    weights = plan["inverse_vol"][0].weights
    assert weights["AAA"] == pytest.approx(0.4)
    assert weights["BBB"] == pytest.approx(0.2)
    assert (weights["CCC"], weights["DDD"]) == (-0.2, -0.2)  # a leg missing a vol keeps equal


def test_equal_control_is_the_real_books_plan_under_its_hold_limit() -> None:
    days = [d for d in all_sessions() if date(2026, 11, 16) <= d <= date(2026, 12, 4)]
    lists = [
        _list(date(2026, 11, 13), Pick("AAA", 0.5, "x"), Pick("BBB", 0.5, "x")),
        _list(date(2026, 11, 20), Pick("AAA", 0.5, "x"), Pick("CCC", -0.5, "x")),
        _list(date(2026, 11, 27), Pick("BBB", -0.5, "x"), Pick("CCC", 0.5, "x")),
    ]
    plan = shadow.build_plans(lists, {}, Market({}, {}, {}, {}, {}), days, 5)["equal"]
    assert plan == shadow.real_plan(lists, 5)
    assert "AAA" not in plan[1].weights  # aged out at five sessions, as the real book does
    assert "CCC" not in plan[2].weights  # a side flip is closed that session


def test_paired_report_uses_common_sessions_with_mean_and_standard_error() -> None:
    days = [date(2026, 12, d) for d in (2, 3, 4, 7)]
    base = dict(zip(days, (100.0, 102.0, 101.0, 103.0), strict=True))
    other = dict(zip(days[:3], (100.0, 101.0, 103.0), strict=True))
    result = shadow.paired_report(base, other)
    assert result.n == 2
    want = [101 / 100 - 102 / 100, 103 / 101 - 101 / 102]
    assert result.mean_daily_difference == pytest.approx(sum(want) / 2)
    assert result.standard_error == pytest.approx(abs(want[0] - want[1]) / 2)
    assert shadow.paired_report(base, {}).mean_daily_difference is None


# ---- the point-in-time edge -------------------------------------------------------------


def test_point_in_time_market_reads_each_session_at_its_own_cutoff() -> None:
    first, second = date(2026, 12, 2), date(2026, 12, 3)
    seen: list[datetime] = []

    def load(tickers: list[str], day: date, cutoff: datetime) -> Market:
        seen.append(cutoff)
        # a source returning the next session's close in the first read must not leak it
        later = {day: 10.0, second: 999.0 if day == first else 99.0}
        return Market({"AAA": later}, {"AAA": later}, {}, {}, {})

    market = shadow_cmd.point_in_time_market(
        [first, second],
        {first: {"AAA"}, second: {"AAA"}},
        datetime(2026, 12, 4, tzinfo=UTC),
        load,
    )
    assert seen == [datetime(2026, 12, 3, 5, tzinfo=UTC), datetime(2026, 12, 4, tzinfo=UTC)]
    assert market.closes["AAA"] == {first: 10.0, second: 99.0}


def test_names_in_play_include_a_holding_on_the_day_it_is_sold() -> None:
    a, b, c = date(2026, 12, 2), date(2026, 12, 3), date(2026, 12, 4)
    plans = {"x": [Rebalance(a, {"AAA": 1.0}), Rebalance(b, {"BBB": 1.0})]}
    assert shadow_cmd.names_by_day(plans, [a, b, c]) == {
        a: {"AAA"},
        b: {"AAA", "BBB"},
        c: {"BBB"},
    }


def test_a_late_risk_row_cannot_change_entry_weights() -> None:
    day = date(2026, 12, 1)
    row: dict[str, object] = {
        "row": "risk_at_list",
        "book": BOOK,
        "list_date": day.isoformat(),
        "known_at": datetime(2026, 12, 2, 16, tzinfo=UTC).isoformat(),  # after the 14:30 open
        "names": [{"symbol": "AAA", "vol": 0.1}],
    }
    now = datetime(2026, 12, 4, tzinfo=UTC)
    assert shadow_cmd.risk_by_list([row], BOOK, now) == {}
    row["known_at"] = datetime(2026, 12, 1, 22, tzinfo=UTC).isoformat()
    assert shadow_cmd.risk_by_list([row], BOOK, now) == {day: {"AAA": 0.1}}


# ---- own files --------------------------------------------------------------------------


def test_state_file_is_the_variants_own_and_a_rerun_adds_nothing(tmp_path: Path) -> None:
    day, gap = date(2026, 12, 2), date(2026, 12, 3)
    at = datetime(2026, 12, 4, tzinfo=UTC)
    market = Market({}, {"AAA": {day: 10.0}}, {}, {}, {})
    rest = (
        at,
        {day: 101.0, gap: 101.0},
        {day: 1.0, gap: 1.0},
        {day: {"AAA": 10.0}, gap: {"AAA": 10.0}},
        market,
    )
    assert shadow_cmd.write_state(tmp_path, "equal", BOOK, *rest) == 2
    assert shadow_cmd.write_state(tmp_path, "equal", BOOK, *rest) == 0
    assert [p.name for p in tmp_path.iterdir()] == ["shadow_equal.jsonl"]
    rows = [json.loads(line) for line in (tmp_path / "shadow_equal.jsonl").read_text().splitlines()]
    assert [(r["session"], r["unpriced"]) for r in rows] == [
        ("2026-12-02", []),
        ("2026-12-03", ["AAA"]),  # carried at its last close, and flagged
    ]
    assert rows[0]["positions"] == {"AAA": 10.0} and rows[0]["cash"] == 1.0
    (tmp_path / "shadow_fixed_hold.jsonl").write_text((tmp_path / "shadow_equal.jsonl").read_text())
    with pytest.raises(RecordError, match="another book or variant"):
        shadow_cmd.write_state(tmp_path, "fixed_hold", BOOK, *rest)


# ---- end to end on a fixture store --------------------------------------------------------

LIST_TEXT = "list_date: {day}\nmodel: m1\nprompt_version: p1\nticker,weight,reason\n{rows}\n"
AT = datetime(2026, 12, 10, 23, 30, tzinfo=UTC)


def _price(i: int, t: str) -> float:
    return 50.0 + i * 0.5 if t == "AAA" else 40.0 + (i % 3) - i * 0.1


def _store(s: Settings, *, late_crash: bool = False) -> None:
    from tradepartner.store.schema import init_schema

    sessions = [d for d in all_sessions() if date(2026, 11, 2) <= d <= date(2026, 12, 15)]
    with duckdb.connect(s.store.path) as conn:
        init_schema(conn)
        for t in ("AAA", "BBB"):
            conn.execute(
                "INSERT INTO listings (security_id, ticker, exchange, valid_from, known_at, "
                "ingested_at, source, provenance) VALUES (?, ?, 'NYSE', '2020-01-01', ?, ?, "
                "'x', 'snapshot')",
                [t, t, datetime(2020, 1, 1, tzinfo=UTC), datetime(2020, 1, 1, tzinfo=UTC)],
            )
            for i, d in enumerate(sessions):
                at = datetime(d.year, d.month, d.day, 21, 30, tzinfo=UTC)
                close = _price(i, t)
                conn.execute(
                    "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                    "volume, known_at, ingested_at, source, provenance) "
                    "VALUES (?, ?, ?, 99, 1, ?, 1000000, ?, ?, 'x', 'bar')",
                    [t, d, close - 0.2, close, at, at],
                )
        if late_crash:  # a revision of Nov 24's AAA close, known only on Dec 1
            known = datetime(2026, 12, 1, 21, 30, tzinfo=UTC)
            conn.execute(
                "INSERT INTO prices_daily (security_id, session, open, high, low, close, "
                "volume, known_at, ingested_at, source, provenance) "
                "VALUES ('AAA', '2026-11-24', 55, 99, 1, 1.0, 1000000, ?, ?, 'x', 'bar')",
                [known, known],
            )


def _lists(s: Settings) -> Path:
    """Nov 13: AAA (hold 3) and BBB (sell above 40.5), entry Nov 16. Nov 18: AAA again and
    BBB flipped short, entry Nov 19 (the flip is closed that session)."""
    d = commands.picks_dir(s, PicksConfig().select(BOOK))
    rows = {
        "2026-11-13": 'AAA,0.04,"facts: a | sell: close below 30 | hold_days: 3"\n'
        'BBB,0.04,"facts: b | sell: close above 40.5"',
        "2026-11-18": 'AAA,0.04,"facts: a | sell: close below 30 | hold_days: 3"\n'
        'BBB,-0.03,"facts: b | sell: close above 45"',
    }
    for day, body in rows.items():
        known = datetime.fromisoformat(day).replace(hour=22, tzinfo=UTC)
        text = LIST_TEXT.format(day=day, rows=body)
        assert record.store_list(d, parse_pick_file(text), known, 99, weekly=False)
    return d


def _held(d: Path, variant: str, day: str) -> dict[str, float]:
    rows = [json.loads(x) for x in shadow_cmd.state_path(d, variant).read_text().splitlines()]
    positions: dict[str, float] = next(r["positions"] for r in rows if r["session"] == day)
    return positions


def test_the_equal_control_reproduces_the_real_books_score(settings: Settings) -> None:
    _store(settings)
    d = _lists(settings)
    shadow_cmd.run_book(settings, BOOK, AT)
    cfg = PicksConfig(control_draws=0).select(BOOK)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        sc = commands.prepare_scoring(conn, cfg, record.stored_lists(d), AT)
    real = simulate(sc.plan, sc.market, sc.days, cfg.start_cash, cfg.book_cost_bp)
    rows = [json.loads(x) for x in shadow_cmd.state_path(d, "equal").read_text().splitlines()]
    assert [date.fromisoformat(r["session"]) for r in rows] == sorted(real.equity)
    for r in rows:
        day = date.fromisoformat(r["session"])
        assert r["equity"] == pytest.approx(real.equity[day])
        assert r["cash"] == pytest.approx(real.cash_by_day[day])
        assert r["positions"] == pytest.approx(real.shares_by_day[day])
        assert r["unpriced"] == []
    assert {p.name for p in d.glob("shadow_*")} == {f"shadow_{v}.jsonl" for v in shadow.VARIANTS}


def test_stated_exit_and_fixed_hold_on_the_fixture_store(settings: Settings) -> None:
    _store(settings)
    d = _lists(settings)
    shadow_cmd.run_book(settings, BOOK, AT)
    # BBB closes 40.9 on Nov 17 (above 40.5): out at the Nov 18 open
    assert set(_held(d, "stated_exit", "2026-11-17")) == {"AAA", "BBB"}
    assert set(_held(d, "stated_exit", "2026-11-18")) == {"AAA"}
    # AAA's hold_days 3 from the Nov 16 entry: out at the Nov 19 open, and out while listed
    assert set(_held(d, "fixed_hold", "2026-11-18")) == {"AAA", "BBB"}
    assert _held(d, "fixed_hold", "2026-11-19") == {}
    assert _held(d, "fixed_hold", "2026-11-24") == {}
    assert set(_held(d, "equal", "2026-11-24")) == {"AAA"}


def test_a_late_revision_never_reaches_the_shadow_books(settings: Settings) -> None:
    _store(settings)
    d = _lists(settings)
    clean = shadow_cmd.run_book(settings, BOOK, AT)
    before = {v: shadow_cmd.state_path(d, v).read_text() for v in shadow.VARIANTS}
    for v in shadow.VARIANTS:
        shadow_cmd.state_path(d, v).unlink()
    Path(settings.store.path).unlink()
    _store(settings, late_crash=True)  # AAA's "close below 30" would fire on the revision
    assert shadow_cmd.run_book(settings, BOOK, AT) == clean
    assert {v: shadow_cmd.state_path(d, v).read_text() for v in shadow.VARIANTS} == before
    # the real score, read as known now, does see it: the test would catch a leak
    cfg = PicksConfig(control_draws=0).select(BOOK)
    with duckdb.connect(settings.store.path, read_only=True) as conn:
        sc = commands.prepare_scoring(conn, cfg, record.stored_lists(d), AT)
    assert sc.market.closes["AAA"][date(2026, 11, 24)] == 1.0


def test_report_gives_paired_differences_and_no_best_book(settings: Settings) -> None:
    _store(settings)
    _lists(settings)
    out = shadow_cmd.run_book(settings, BOOK, AT, report=True)
    for v in shadow.VARIANTS:
        assert f"  {v}: " in out
    assert out.count("vs real book mean n/a SE n/a n=0") == 4  # no journal snapshots here
    assert out.count("vs equal control mean") == 3
    assert "best" not in out.lower()
    assert "no variant is ranked" in out


def test_a_list_stored_after_its_entry_open_is_left_out(settings: Settings) -> None:
    _store(settings)
    d = commands.picks_dir(settings, PicksConfig().select(BOOK))
    text = LIST_TEXT.format(day="2026-11-13", rows='AAA,0.04,"facts: a | sell: close below 1"')
    stored_at = datetime(2026, 11, 16, 15, tzinfo=UTC)  # after the Nov 16 open
    assert record.store_list(d, parse_pick_file(text), stored_at, 99, weekly=False)
    out = shadow_cmd.run_book(settings, BOOK, AT)
    assert "no stored lists known before their entry open (1 list(s)" in out
    assert not list(d.glob("shadow_*"))


def test_a_damaged_shadow_file_is_a_refusal_and_the_cli_reports_it(settings: Settings) -> None:
    _store(settings)
    d = _lists(settings)
    shadow_cmd.run_book(settings, BOOK, AT)
    path = shadow_cmd.state_path(d, "inverse_vol")
    path.write_text(path.read_text().replace('"cash": ', '"cash": 1', 1))
    with pytest.raises(Refused):
        shadow_cmd.run_book(settings, BOOK, AT)
    assert "shadow skipped (Refused" in shadow_cmd.nightly_step(settings, lambda: AT, BOOK)
    app = cli.make_app(settings=lambda: settings, clock=lambda: AT)
    res = CliRunner().invoke(app, ["picks", "shadow", "--book", BOOK])
    assert res.exit_code == 1
    assert "shadow" in res.output


def test_cli_prints_the_report(settings: Settings) -> None:
    _store(settings)
    _lists(settings)
    app = cli.make_app(settings=lambda: settings, clock=lambda: AT)
    res = CliRunner().invoke(app, ["picks", "shadow", "--book", BOOK, "--report"])
    assert res.exit_code == 0, res.output
    assert "vs equal control" in res.output


# ---- the nightly ------------------------------------------------------------------------


def test_the_nightly_has_a_shadow_step_per_book_after_the_journal(settings: Settings) -> None:
    names = [n for n, _ in nt.default_steps(settings, lambda: AT)]
    for b in PicksConfig().books:
        journal_at, shadow_at = names.index(f"journal {b}"), names.index(f"shadow {b}")
        assert journal_at < shadow_at < names.index("backup records")


def test_shadow_trouble_never_fails_the_nightly(
    settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken(*args: object, **kwargs: object) -> str:
        raise ValueError("missing bars")

    monkeypatch.setattr(shadow_cmd, "run_book", broken)
    out = nt._shadow_step(settings, lambda: AT, BOOK)
    assert "shadow skipped (ValueError: missing bars)" in out
    import tradepartner.picks

    monkeypatch.delattr(tradepartner.picks, "shadow_cmd")
    monkeypatch.setitem(sys.modules, "tradepartner.picks.shadow_cmd", None)  # import fails
    out = nt._shadow_step(settings, lambda: AT, BOOK)
    assert out == f"{BOOK}: shadow skipped (ModuleNotFoundError)"
