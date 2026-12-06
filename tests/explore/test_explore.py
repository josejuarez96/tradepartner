"""`tradepartner explore` (spike, #3768): conditions, holdout cut, clustering, log."""

from __future__ import annotations

import hashlib
import json
import math
from datetime import UTC, date, datetime, timedelta
from pathlib import Path

import duckdb
import polars as pl
import pytest
from typer.testing import CliRunner

from tradepartner.calendar import all_sessions, session_close
from tradepartner.cli import make_app
from tradepartner.config import Settings
from tradepartner.explore import stats
from tradepartner.explore.conditions import CONDITIONS, Ctx, fundamental_yoy_asof
from tradepartner.explore.engine import Result, Row, run_question
from tradepartner.explore.log import Plan, append_plan, append_result, log_path, read_log
from tradepartner.explore.passrule import (
    INTERESTING,
    NOTHING,
    TOO_FEW,
    LookRule,
    PromotionRule,
    check_promotion,
    read_look,
)
from tradepartner.explore.runner import run_file
from tradepartner.explore.spec import Question, QuestionError, parse_question
from tradepartner.store import schema
from tradepartner.store.db import configure_connection

S = [d for d in all_sessions() if d >= date(2019, 1, 2)][:120]
NOW = session_close(S[119])
KNOWN = datetime(2019, 1, 1, tzinfo=UTC)


def _closes() -> dict[str, list[float]]:
    a = [10.0] * 50 + [8.0] * 4 + [12.0] * 66  # below its 5-bar mean on sessions 50..53
    c = ([10.0] * 60 + [8.0] * 6)[:66]  # delisted: bars stop after session 65
    return {
        "SEC_SPY": [100.0 + 0.1 * i for i in range(120)],
        "SEC_A": a,
        "SEC_B": [10.0] * 120,
        "SEC_C": c,
    }


def _populate(conn: duckdb.DuckDBPyConnection, holdout: date | None = None) -> None:
    for sid, cik, bench in (
        ("SEC_SPY", "CIK_SPY", True),
        ("SEC_A", "CIK_A", False),
        ("SEC_B", "CIK_B", False),
        ("SEC_C", "CIK_C", False),
    ):
        conn.execute(
            "INSERT INTO securities VALUES (?,?,?,?,?,?,?,?,FALSE)",
            [sid, cik, sid, bench, KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO listings VALUES (?,?,?,?,?,?,?,?,?,FALSE)",
            [sid, sid[4:], "NYSE", "x", S[0], KNOWN, KNOWN, "config", "snapshot_static"],
        )
        conn.execute(
            "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
            [sid, 7372, "common", "common_default", KNOWN, KNOWN, "edgar", "filing", None],
        )
        for i, px in enumerate(_closes()[sid]):
            at = session_close(S[i])
            conn.execute(
                "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                [sid, S[i], px, px, px, px, 1_000_000, at, at, "alpaca", "bar"],
            )
    if holdout is not None:
        conn.execute(
            "INSERT INTO hypotheses VALUES (1,'h','momentum','t','d','x','{}','y',?,?,?,?,'t')",
            [S[0], holdout, date(2030, 1, 1), KNOWN],
        )


@pytest.fixture
def store() -> duckdb.DuckDBPyConnection:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    return conn


def _settings(read_forms: bool = False, path: str = "data/x.duckdb") -> Settings:
    return Settings(
        _env_file=None, events={"sec_forms_read_enabled": read_forms}, store={"path": path}
    )


def _q(event: str, comparison: str = "", horizons: str = "5", extra: str = "") -> str:
    return f'name = "t"\n{event}\n{comparison}\n[outcome]\nhorizons = [{horizons}]\n{extra}'


BELOW = '[[event]]\ncondition = "price_vs_sma"\nn = 5\nside = "below"\n'
BIG_DROP = '[[event]]\ncondition = "return"\nn = 1\nthreshold = -0.1\nside = "below"\n'
ALL_OTHER = "[comparison]\nkind = 'all_other'\n"


def _run(store: duckdb.DuckDBPyConnection, text: str, **kw: object):  # type: ignore[no-untyped-def]
    return run_question(store, _settings(**kw), parse_question(text), NOW)  # type: ignore[arg-type]


def test_store_is_released_before_computing(store: duckdb.DuckDBPyConnection) -> None:
    """The file lock is not held while the statistics run: release comes after the reads,
    and nothing touches the connection afterwards."""
    expected = (
        _run(store, _q(BELOW, ALL_OTHER, extra="[universe]\ncommon_only = true\n")).rows[0].events
    )
    released: list[bool] = []

    def release() -> None:
        released.append(True)
        store.close()

    res = run_question(
        store,
        _settings(),
        parse_question(_q(BELOW, ALL_OTHER, extra="[universe]\ncommon_only = true\n")),
        NOW,
        release=release,
    )
    assert released == [True]
    assert res.rows[0].events == expected


def test_price_condition_counts_and_hand_computed_outcome(
    store: duckdb.DuckDBPyConnection,
) -> None:
    r = _run(store, _q(BELOW, ALL_OTHER)).rows[0]
    # A: sessions 50..53; C (delisted, included): 60..63
    assert r.events == 8
    # entry = next open, exit = close 5 sessions after the event day; delisted C carries its
    # last close: A gains 0.5 three times and 0 once, C stays flat
    assert r.mean_event == pytest.approx(1.5 / 8)
    assert r.comparison_n > 0 and r.mean_comparison is not None


def test_and_combination_narrows_events(store: duckdb.DuckDBPyConnection) -> None:
    r = _run(store, _q(BELOW + BIG_DROP, ALL_OTHER)).rows[0]
    assert r.events == 2  # only the day each name fell 20%


def test_historical_top_liquidity_rank_uses_event_date_stock_type(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE prices_daily SET volume = 2000000 WHERE security_id = 'SEC_A'")
    later = session_close(S[80])
    store.execute(
        "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
        ["SEC_A", 7372, "etf", "type_revision", later, later, "edgar", "filing", None],
    )
    q = _q(
        BIG_DROP,
        extra="[universe]\ncommon_only = true\ntop_n_by_liquidity = 1\nmin_price = 5\n",
    )
    assert _run(store, q).rows[0].events == 1
    earlier = session_close(S[20])
    store.execute(
        "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
        ["SEC_A", 7372, "etf", "type_revision", earlier, earlier, "edgar", "filing", None],
    )
    assert _run(store, q).rows[0].events == 0


def test_historical_top_liquidity_reports_missing_event_date_type(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("DELETE FROM classifications WHERE security_id = 'SEC_A'")
    q = _q(
        BIG_DROP,
        extra="[universe]\ncommon_only = true\ntop_n_by_liquidity = 1\nmin_price = 5\n",
    )
    result = _run(store, q)
    assert result.rows[0].events == 0
    assert any("no classification known at the event: h5 1" in note for note in result.notes)


def test_comparison_same_date_fail_only_uses_event_dates(
    store: duckdb.DuckDBPyConnection,
) -> None:
    r = _run(store, _q(BELOW, "[comparison]\nkind = 'same_date_fail'\n")).rows[0]
    assert r.same_date_dates == 8 - 0 or r.same_date_dates > 0
    assert r.comparison_n < _run(store, _q(BELOW, ALL_OTHER)).rows[0].comparison_n


def test_other_conditions_fire(store: duckdb.DuckDBPyConnection) -> None:
    hi = '[[event]]\ncondition = "new_extreme"\nn = 10\nside = "high"\n'
    assert _run(store, _q(hi)).rows[0].events >= 1  # A jumps to a new high at 54
    spy_up = '[[event]]\ncondition = "spy_vs_sma"\nn = 5\nside = "above"\n'
    assert _run(store, _q(BELOW + spy_up)).rows[0].events == 8
    vol = '[[event]]\ncondition = "rel_volume"\nn = 5\nmultiple = 2\n'
    assert _run(store, _q(vol)).rows[0].events == 0  # flat volume never doubles
    ret = '[[event]]\ncondition = "return"\nn = 1\nthreshold = 0.1\nside = "above"\n'
    assert _run(store, _q(ret)).rows[0].events == 1  # A's jump at 54


def test_a_standalone_spy_condition_runs(store: duckdb.DuckDBPyConnection) -> None:
    spy_up = '[[event]]\ncondition = "spy_vs_sma"\nn = 5\nside = "above"\n'
    assert _run(store, _q(spy_up)).rows[0].events > 0


def test_outcome_kinds(store: duckdb.DuckDBPyConnection) -> None:
    ex = _run(store, _q(BELOW, ALL_OTHER, extra=""))  # forward_return
    spy = _run(store, _q(BELOW, ALL_OTHER).replace("[outcome]", "[outcome]\nkind = 'excess_spy'"))
    assert spy.rows[0].mean_event < ex.rows[0].mean_event  # SPY rose, so excess is lower
    vol = _run(store, _q(BELOW, ALL_OTHER).replace("[outcome]", "[outcome]\nkind = 'vol_change'"))
    assert vol.rows[0].events > 0
    cmp_ = _run(
        store,
        _q(BELOW, ALL_OTHER).replace("[outcome]", "[outcome]\nkind = 'excess_comparison'"),
    )
    assert cmp_.rows[0].mean_comparison == pytest.approx(0.0, abs=1e-9)


def test_cost_is_deducted_only_when_given(store: duckdb.DuckDBPyConnection) -> None:
    base = _run(store, _q(BELOW)).rows[0].mean_event
    q = parse_question(_q(BELOW))
    costed = run_question(store, _settings(), q, NOW, cost_bp=100.0).rows[0].mean_event
    assert costed == pytest.approx(base - 0.01)


def test_universe_filters(store: duckdb.DuckDBPyConnection) -> None:
    r = _run(store, _q(BELOW, extra="[universe]\nmin_price = 9\n")).rows[0]
    assert r.events == 0  # every event day closes at 8 dollars, under the floor
    r = _run(store, _q(BELOW, extra="[universe]\nmin_price = 8\n")).rows[0]
    assert r.events == 8
    store.execute("UPDATE classifications SET security_type = 'etf' WHERE security_id = 'SEC_A'")
    r = _run(store, _q(BELOW, extra="[universe]\ncommon_only = true\n")).rows[0]
    assert r.events == 4  # only C is common now


def test_holdout_cut_drops_events_whose_window_passes_the_boundary() -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn, holdout=S[56])
    res = run_question(conn, _settings(), parse_question(_q(BELOW, horizons="1, 5")), NOW)
    assert res.last_session == S[55]  # nothing at or after the boundary is read
    one, five = res.rows
    assert one.events == 4  # A's events 50..53 all exit by 54
    # a 5-session window from event 50 ends on 55 (kept), from 51 on 56 (dropped, not
    # truncated); C's events (60..63) are past the cut altogether
    assert five.events == 1


def test_oracle_family_does_not_set_the_boundary() -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn, holdout=S[56])
    conn.execute("UPDATE hypotheses SET family = 'oracle'")
    res = run_question(conn, _settings(), parse_question(_q(BELOW)), NOW)
    assert res.last_session == S[119]


def _ctx(f4: pl.DataFrame | None = None, facts: pl.DataFrame | None = None) -> Ctx:
    sess = S[:30]
    cal = pl.DataFrame(
        {"session": sess, "si": list(range(30)), "cl": [session_close(d) for d in sess]}
    ).with_columns(pl.col("si").cast(pl.Int32), pl.col("cl").dt.cast_time_unit("us"))
    p = cal.select(
        pl.lit("SEC_A").alias("security_id"), "si", "cl", pl.lit(10.0).alias("close")
    ).with_row_index("rid")
    ciks = pl.DataFrame({"security_id": ["SEC_A"], "cik": ["CIK_A"]})
    return Ctx(p, cal, None, ciks, f4, facts)


def test_insider_filing_known_after_the_event_day_never_triggers() -> None:
    late = session_close(S[12])  # accepted after the S[11] close and before S[12]'s
    f4 = pl.DataFrame(
        {
            "issuer_cik": ["CIK_A"],
            "transaction_code": ["P"],
            "shares": [1000.0],
            "known_at": [late],
            "date_of_original_submission": [None],
            "form": ["4"],
        },
        schema_overrides={"date_of_original_submission": pl.Date, "form": pl.String},
    )
    ctx = _ctx(f4=f4)
    flag = CONDITIONS["insider_net"].build(ctx, {"n": 5, "side": "buy", "min_shares": 0.0})
    on = [i for i, v in enumerate(flag.to_list()) if v]
    assert on == [12, 13, 14, 15, 16]  # known at S[12]'s close: first usable on S[12]
    sell = CONDITIONS["insider_net"].build(ctx, {"n": 5, "side": "sell", "min_shares": 0.0})
    assert not any(sell.to_list())


def test_insider_filing_known_before_the_panel_starts_never_triggers() -> None:
    f4 = pl.DataFrame(
        {
            "issuer_cik": ["CIK_A"],
            "transaction_code": ["P"],
            "shares": [1000.0],
            "known_at": [session_close(S[0]) - timedelta(days=2000)],
            "date_of_original_submission": [None],
            "form": ["4"],
        },
        schema_overrides={"date_of_original_submission": pl.Date, "form": pl.String},
    )
    flag = CONDITIONS["insider_net"].build(_ctx(f4=f4), {"n": 5, "side": "buy", "min_shares": 0.0})
    assert not any(flag.to_list())


def test_fundamental_known_after_the_event_day_never_triggers() -> None:
    def fact(end: date, days: int, value: float, known: datetime) -> dict[str, object]:
        return {
            "security_id": "SEC_A",
            "fact_name": "revenue",
            "xbrl_tag": "us-gaap:Revenues",
            "period_start": end - timedelta(days=days),
            "period_end": end,
            "period_days": days,
            "value": value,
            "known_at": known,
        }

    facts = pl.DataFrame(
        [
            fact(date(2018, 3, 31), 90, 100.0, datetime(2018, 5, 1, tzinfo=UTC)),
            fact(date(2019, 3, 31), 90, 130.0, session_close(S[10])),
        ]
    )
    flag = CONDITIONS["fundamental_yoy"].build(
        _ctx(facts=facts),
        {
            "fact": "revenue",
            "threshold": 0.2,
            "side": "above",
            "period": "quarter",
            "max_age_days": 200,
        },
    )
    vals = flag.to_list()
    assert vals[9] is None  # not yet reported: unknown, never true
    assert all(v is True for v in vals[10:])  # +30% year over year from its known_at on


def test_fundamental_q2_growth_uses_discrete_quarters() -> None:
    rows = []
    for year, q1, h1 in ((2018, 10.0, 30.0), (2019, 20.0, 50.0)):
        for end, value in ((date(year, 3, 31), q1), (date(year, 6, 30), h1)):
            start = date(year, 1, 1)
            rows.append(
                {
                    "security_id": "SEC_A",
                    "fact_name": "revenue",
                    "xbrl_tag": "us-gaap:Revenues",
                    "period_start": start,
                    "period_end": end,
                    "period_days": (end - start).days,
                    "value": value,
                    "known_at": datetime(year, 8, 1, tzinfo=UTC),
                }
            )
    base = _ctx(facts=pl.DataFrame(rows))
    event = pl.DataFrame(
        {"rid": [0], "security_id": ["SEC_A"], "cl": [datetime(2019, 9, 1, tzinfo=UTC)]}
    )
    ctx = Ctx(event, base.cal, base.spy_id, base.ciks, base.f4, base.facts)
    got = fundamental_yoy_asof(ctx, "revenue", "quarter", 400)
    assert got["g"][0] == pytest.approx(0.5)  # Q2: (50 - 20) / (30 - 10) - 1


def test_fundamental_q4_growth_is_annual_less_nine_months_once_both_are_known() -> None:
    k_2019 = datetime(2020, 2, 20, tzinfo=UTC)  # the 2019 10-K
    rows = []
    for year, m9, fy, known_fy in (
        (2018, 60.0, 100.0, datetime(2019, 2, 20, tzinfo=UTC)),
        (2019, 70.0, 130.0, k_2019),
    ):
        for end, value, known in (
            (date(year, 9, 30), m9, datetime(year, 11, 1, tzinfo=UTC)),
            (date(year, 12, 31), fy, known_fy),
        ):
            start = date(year, 1, 1)
            rows.append(
                {
                    "security_id": "SEC_A",
                    "fact_name": "revenue",
                    "xbrl_tag": "us-gaap:Revenues",
                    "period_start": start,
                    "period_end": end,
                    "period_days": (end - start).days,
                    "value": value,
                    "known_at": known,
                }
            )
    base = _ctx(facts=pl.DataFrame(rows))
    cl = [datetime(2020, 2, 19, tzinfo=UTC), k_2019]
    event = pl.DataFrame({"rid": [0, 1], "security_id": ["SEC_A"] * 2, "cl": cl})
    ctx = Ctx(event, base.cal, base.spy_id, base.ciks, base.f4, base.facts)
    got = fundamental_yoy_asof(ctx, "revenue", "quarter", 400)
    assert got["g"][0] is None  # the day before the 10-K: Q4 2019 unknown, Q3 not derivable
    assert got["g"][1] == pytest.approx(0.5)  # Q4: (130 - 70) / (100 - 60) - 1
    assert got["ka"][1] == k_2019


def _fact_row(
    start: date, end: date, value: float, known: datetime, tag: str = "us-gaap:Revenues"
) -> dict[str, object]:
    return {
        "security_id": "SEC_A",
        "fact_name": "revenue",
        "xbrl_tag": tag,
        "period_start": start,
        "period_end": end,
        "period_days": (end - start).days,
        "value": value,
        "known_at": known,
    }


def _quarter_g(rows: list[dict[str, object]], closes: list[datetime]) -> list[float | None]:
    base = _ctx(facts=pl.DataFrame(rows))
    event = pl.DataFrame(
        {"rid": list(range(len(closes))), "security_id": ["SEC_A"] * len(closes), "cl": closes},
        schema_overrides={"cl": pl.Datetime("us", "UTC")},
    )
    ctx = Ctx(event, base.cal, base.spy_id, base.ciks, base.f4, base.facts)
    got: list[float | None] = fundamental_yoy_asof(ctx, "revenue", "quarter", 400)["g"].to_list()
    return got


def test_fundamental_a_later_reported_quarter_never_changes_an_earlier_event() -> None:
    """quant-auditor on #3938: a three-month figure first known a year later wins over
    the subtraction only from its own known_at, whatever the panel's last close."""
    rows = []
    for year, q1, h1 in ((2018, 10.0, 30.0), (2019, 20.0, 50.0)):
        known = datetime(year, 8, 1, tzinfo=UTC)
        rows += [
            _fact_row(date(year, 1, 1), date(year, 3, 31), q1, known),
            _fact_row(date(year, 1, 1), date(year, 6, 30), h1, known),
        ]
    rows.append(  # a comparative Q2 2019, first stored with the 2020 10-Q
        _fact_row(date(2019, 4, 1), date(2019, 6, 30), 31.0, datetime(2020, 8, 1, tzinfo=UTC))
    )
    early, later = datetime(2019, 9, 1, tzinfo=UTC), datetime(2020, 9, 1, tzinfo=UTC)
    assert _quarter_g(rows, [early]) == [pytest.approx(0.5)]  # (50 - 20) / (30 - 10) - 1
    assert _quarter_g(rows, [early, later]) == [pytest.approx(0.5), pytest.approx(0.55)]


def test_fundamental_growth_is_withdrawn_when_its_quarter_turns_underivable() -> None:
    """quant-auditor on #3938: a later earlier-figure that leaves Q3 underivable withdraws
    the growth from its known_at on, rather than keeping the stale value."""
    rows = []
    for year, h1, m9 in ((2018, 30.0, 50.0), (2019, 40.0, 70.0)):
        known = datetime(year, 11, 1, tzinfo=UTC)
        rows += [
            _fact_row(date(year, 1, 1), date(year, 6, 30), h1, known),
            _fact_row(date(year, 1, 1), date(year, 9, 30), m9, known),
        ]
    late = datetime(2020, 3, 1, tzinfo=UTC)  # a seven-month figure, stored late
    rows.append(_fact_row(date(2019, 1, 1), date(2019, 7, 31), 50.0, late))
    before, after = datetime(2020, 2, 1, tzinfo=UTC), datetime(2020, 3, 2, tzinfo=UTC)
    assert _quarter_g(rows, [before, after]) == [pytest.approx(0.5), None]  # Q3: 30 / 20 - 1


def test_fundamental_quarters_mixing_concepts_are_not_subtracted() -> None:
    rows = []
    for year, q1, h1 in ((2018, 10.0, 30.0), (2019, 20.0, 50.0)):
        known = datetime(year, 8, 1, tzinfo=UTC)
        tag = (
            "us-gaap:RevenueFromContractWithCustomerExcludingAssessedTax" if year == 2019 else None
        )
        rows += [
            _fact_row(date(year, 1, 1), date(year, 3, 31), q1, known),
            _fact_row(date(year, 1, 1), date(year, 6, 30), h1, known, tag or "us-gaap:Revenues"),
        ]
    # Q2 2019 cannot be made; Q1 2019 against Q1 2018 is the latest pair: +100%
    assert _quarter_g(rows, [datetime(2019, 9, 1, tzinfo=UTC)]) == [pytest.approx(1.0)]


def _oracle_quarter_g(
    rows: list[dict[str, object]], cl: datetime, max_age: int = 400
) -> float | None:
    """Growth at `cl` from `derive_statement_facts` alone: the quarters derivable from the
    facts known by `cl`, each against the one 355-375 days earlier (the earliest-known
    pair), the latest-known pair winning, and nothing once it is `max_age` days old."""
    from tradepartner.store.statement_derivation import ReportedFact, derive_statement_facts

    reported = [
        ReportedFact(
            "revenue",
            r["value"],  # type: ignore[arg-type]
            r["period_start"],  # type: ignore[arg-type]
            r["period_end"],  # type: ignore[arg-type]
            r["period_days"],  # type: ignore[arg-type]
            r["known_at"],  # type: ignore[arg-type]
            r["xbrl_tag"],  # type: ignore[arg-type]
        )
        for r in rows
    ]
    quarters = {
        d.period_end: d
        for d in derive_statement_facts(reported, cl)
        if d.basis == "quarter" and d.value is not None
    }
    pairs: dict[date, tuple[datetime, float | None]] = {}
    for end, cur in quarters.items():
        found = []
        for days in range(355, 376):
            prior = quarters.get(end - timedelta(days=days))
            if prior is not None:
                assert cur.value is not None and prior.value is not None
                g = cur.value / prior.value - 1 if cur.value > 0 and prior.value > 0 else None
                found.append((max(cur.known_at, prior.known_at), g))
        if found:
            pairs[end] = min(found, key=lambda f: f[0])
    if not pairs:
        return None
    ka, g = pairs[max(pairs, key=lambda e: (pairs[e][0], e))]
    return g if (cl - ka).days <= max_age else None


def test_fundamental_a_later_fact_that_empties_the_only_pair_clears_the_growth() -> None:
    """#3942 (quant-auditor on #3938): a later-known figure that makes the only valid
    quarter pair underivable must null the growth from its own known_at, not leave the
    old figure up until max_age_days runs out."""
    rows: list[dict[str, object]] = []
    for year, a, x in ((2018, 10.0, 30.0), (2019, 20.0, 50.0)):
        known = datetime(year, 8, 1, tzinfo=UTC)
        rows += [
            _fact_row(date(year, 1, 1), date(year, 4, 20), a, known),
            _fact_row(date(year, 1, 1), date(year, 7, 20), x, known),
        ]
    # a later 2019 figure ending between them: the quarter ending 2019-07-20 is gone
    later = datetime(2019, 10, 1, tzinfo=UTC)
    rows.append(_fact_row(date(2019, 1, 1), date(2019, 5, 31), 33.0, later))
    c1, c2 = datetime(2019, 9, 1, tzinfo=UTC), datetime(2019, 11, 1, tzinfo=UTC)
    assert _quarter_g(rows, [c1]) == [pytest.approx(0.5)]
    assert _quarter_g(rows, [c1, c2]) == [pytest.approx(0.5), None]
    assert _quarter_g([r for r in rows if r["known_at"] <= c2], [c2]) == [None]  # type: ignore[operator]


@pytest.mark.parametrize("seed", range(40))
def test_fundamental_quarter_growth_at_a_close_ignores_every_later_fact(seed: int) -> None:
    """Property: the growth at each close equals the one computed from only the facts
    known by that close, with the panel cut there (no look-ahead, panel-independent)."""
    import random

    rng = random.Random(seed)
    rows: list[dict[str, object]] = []
    for year in range(2015, 2020):
        start = date(year, 1, 1)
        ends = [
            e + timedelta(days=rng.choice([0, 0, 0, -3, 2, 6]))  # 52/53-week year ends
            for e in (date(year, 3, 31), date(year, 6, 30), date(year, 9, 30), date(year, 12, 31))
        ]
        for i, end in enumerate(ends):
            filed = datetime(end.year, end.month, 1, tzinfo=UTC) + timedelta(days=75)
            known = filed + timedelta(days=rng.choice([0, 0, 0, 200, 500]))
            tag = rng.choice(["us-gaap:Revenues"] * 5 + ["us-gaap:SalesRevenueNet"])
            if rng.random() < 0.85:  # year to date
                rows.append(_fact_row(start, end, rng.uniform(-5, 100) * (i + 1), known, tag))
            if rng.random() < 0.15:  # an odd-length stub that is no quarter or year-to-date
                stub = end - timedelta(days=rng.choice([20, 45, 120, 140]))
                rows.append(_fact_row(stub, end, rng.uniform(1, 50), known, tag))
            if i and rng.random() < 0.4:  # a reported three months, maybe much later
                q_known = known + timedelta(days=rng.choice([0, 30, 400]))
                q_start = ends[i - 1] + timedelta(days=1)
                rows.append(_fact_row(q_start, end, rng.uniform(-5, 100), q_known, tag))
    closes = [datetime(2016, 1, 15, tzinfo=UTC) + timedelta(days=37 * k) for k in range(60)]
    full = _quarter_g(rows, closes)
    for cl, got in zip(closes, full, strict=True):
        known_rows = [r for r in rows if r["known_at"] <= cl]  # type: ignore[operator]
        alone = _quarter_g(known_rows, [cl]) if known_rows else [None]
        assert got == alone[0] or (got is not None and got == pytest.approx(alone[0])), cl
        want = _oracle_quarter_g(rows, cl)
        assert got == want or (got is not None and got == pytest.approx(want)), cl


def test_insider_conditions_say_so_when_form4_reads_are_off(
    store: duckdb.DuckDBPyConnection,
) -> None:
    ins = '[[event]]\ncondition = "insider_net"\nn = 5\nside = "buy"\n'
    with pytest.raises(QuestionError, match="sec_forms_read_enabled"):
        _run(store, _q(ins))
    # reads on: the empty table is a real zero, reported as zero events
    assert _run(store, _q(ins), read_forms=True).rows[0].events == 0


def test_clustered_standard_error_on_a_hand_computed_example() -> None:
    # cluster A: (x=1,y=3) (x=0,y=1); cluster B: (x=1,y=5) (x=0,y=1)
    # beta = 4 - 1 = 3; xd = +-0.5; u = -1, 0 | +1, 0; score sums -0.5, +0.5
    # se = sqrt(2 * 0.5) / sum(xd^2) = 1 / 1
    d, se, g = stats.cluster_diff([3, 1, 5, 1], [True, False, True, False], ["A", "A", "B", "B"])
    assert (d, se, g) == (pytest.approx(3.0), pytest.approx(1.0), 2)
    m, se, g = stats.cluster_mean([1.0, 3.0, 5.0, 7.0], ["A", "A", "B", "B"])
    # cluster sums of (y - 4): -4 and +4 -> sqrt(2 * 32) / 4 = 2
    assert (m, se, g) == (pytest.approx(4.0), pytest.approx(2.0), 2)


def test_independent_events_use_non_overlapping_windows() -> None:
    # same name at 0, 3, 5, 10 with a 5-session window keeps 0, 5, 10
    assert stats.independent_events([0, 3, 5, 10], ["x"] * 4, 5) == 3
    assert stats.independent_events([0, 1], ["x", "y"], 5) == 2


def test_bad_question_files_are_refused() -> None:
    with pytest.raises(QuestionError, match="unknown condition"):
        parse_question('name="t"\n[[event]]\ncondition="nope"\n')
    with pytest.raises(QuestionError, match="required"):
        parse_question('name="t"\n[[event]]\ncondition="return"\nn=5\n')
    with pytest.raises(QuestionError, match="excess_comparison"):
        parse_question('name="t"\n' + BELOW + '[outcome]\nkind="excess_comparison"\n')


REG = 'question_id = "q1"\nexpected_sign = "+"\nproposer = "human"\n'


def _file_store(tmp_path: Path) -> Path:
    db = tmp_path / "data" / "s.duckdb"
    db.parent.mkdir()
    conn = duckdb.connect(str(db))
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    conn.close()
    return db


def test_log_is_append_only_and_cli_runs_end_to_end(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    s = _settings(path=str(db))
    app = make_app(settings=lambda: s, clock=lambda: NOW)
    r1 = CliRunner().invoke(app, ["explore", "run", str(q), "--cost-bp", "10"])
    assert r1.exit_code == 0, r1.output
    assert "CAVEATS" in r1.output and "this is run 1" in r1.output and "10bp" in r1.output
    assert "too few independent events (computed by code; not a pass or fail)" in r1.output
    r2 = CliRunner().invoke(app, ["explore", "run", str(q), "--cost-bp", "20"])
    assert "this is run 2" in r2.output and "20bp" in r2.output
    log = log_path(db)
    assert log.parent == db.parent
    lines = read_log(log)
    assert [e["kind"] for e in lines] == ["plan", "result", "plan", "result"]
    assert lines[0]["file_sha256"] == lines[2]["file_sha256"] and lines[0]["at"].endswith("+00:00")
    out = CliRunner().invoke(app, ["explore", "log"]).output
    assert out.startswith("2 explore run(s) on record (2 planned)")
    store_after = duckdb.connect(str(db), read_only=True)
    assert store_after.execute("SELECT count(*) FROM hypotheses").fetchone() == (0,)
    store_after.close()
    first = log.read_text().splitlines()[0]
    CliRunner().invoke(app, ["explore", "run", str(q), "--cost-bp", "30"])
    assert log.read_text().splitlines()[0] == first  # earlier lines are never rewritten
    json.loads(first)
    assert not math.isnan(lines[1]["headline"][0]["mean_event"])  # type: ignore[index]


def test_the_example_question_file_parses() -> None:
    q = parse_question((Path(__file__).parent / "example_question.toml").read_text())
    assert [c.name for c in q.event] == ["price_vs_sma", "spy_vs_sma"]
    assert q.horizons == (20, 60) and q.universe.common_only


def test_development_boundary_and_sealed_periods_also_set_the_limit() -> None:
    from tradepartner.store import registry

    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    registry.write_development_boundary(conn, boundary=S[40], reason="test boundary")
    res = run_question(conn, _settings(), parse_question(_q(BELOW)), NOW)
    assert res.last_session == S[40] and "development boundary" in res.notes[0]


def test_sealed_research_period_sets_the_limit() -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    conn.execute(
        "INSERT INTO research_datasets VALUES (1, 'd', 'v', 'p', 's', 1, ?, ?, NULL, NULL, NULL, "
        "'{}', '[]', ?, FALSE, NULL, 'c', FALSE, NULL, now())",
        [S[0], S[59], json.dumps([[S[40].isoformat(), S[59].isoformat()]])],
    )
    res = run_question(conn, _settings(), parse_question(_q(BELOW)), NOW)
    assert "sealed research period" in res.notes[0]
    assert res.last_session < S[40]


def test_flags_do_not_change_when_later_bars_are_removed() -> None:
    """Truncation invariance: a condition on day d reads nothing after d."""
    rows = [(i, 10 + (i * 7 % 5) + (i % 9) * 0.3, 1000 + (i * 13 % 7) * 100) for i in range(30)]

    def ctx(n: int) -> Ctx:
        sess = S[:n]
        cal = pl.DataFrame(
            {"session": sess, "si": list(range(n)), "cl": [session_close(d) for d in sess]}
        ).with_columns(pl.col("si").cast(pl.Int32), pl.col("cl").dt.cast_time_unit("us"))
        p = cal.with_columns(
            pl.lit("SEC_A").alias("security_id"),
            pl.Series("close", [r[1] for r in rows[:n]]),
            pl.Series("volume", [r[2] for r in rows[:n]]),
        ).with_row_index("rid")
        return Ctx(p, cal, "SEC_A", pl.DataFrame({"security_id": [], "cik": []}), None, None)

    cases = {
        "price_vs_sma": {"n": 5, "side": "below"},
        "return": {"n": 3, "threshold": 0.0, "side": "above"},
        "new_extreme": {"n": 6, "side": "low"},
        "rel_volume": {"n": 4, "multiple": 1.0},
        "spy_vs_sma": {"n": 5, "side": "above"},
    }
    for name, params in cases.items():
        full = CONDITIONS[name].build(ctx(30), params).to_list()
        cut = CONDITIONS[name].build(ctx(18), params).to_list()
        assert full[:18] == cut, name


def test_event_set_is_unchanged_when_later_bars_are_removed() -> None:
    """Run-level truncation invariance: eligibility (dv20, price) reads nothing ahead."""
    k = 52
    full = duckdb.connect(":memory:")
    cut = duckdb.connect(":memory:")
    for c in (full, cut):
        configure_connection(c)
        schema.init_schema(c)
        _populate(c)
    cut.execute("DELETE FROM prices_daily WHERE session > ?", [S[k]])
    # after k the full store's volume collapses: a forward-looking dollar-volume filter
    # would drop the events near k there but not in the truncated store
    full.execute("UPDATE prices_daily SET volume = 1 WHERE session > ?", [S[k]])
    floor = "[universe]\nmin_median_dollar_volume = 5000000\nend = " + f"{S[k - 1].isoformat()}\n"
    text = _q(BELOW, horizons="1", extra=floor)
    a = run_question(full, _settings(), parse_question(text), NOW).rows[0]
    b = run_question(cut, _settings(), parse_question(text), NOW).rows[0]
    assert a.events == b.events == 2  # sessions 50 and 51
    assert a.mean_event == pytest.approx(b.mean_event)
    # the panel itself: every dv20 up to k is the same with or without the later bars
    from tradepartner.explore.engine import _panel

    q = parse_question(text)
    pa = _panel(full, _settings(), q, NOW, S[119])[0].filter(pl.col("si") <= k)
    pb = _panel(cut, _settings(), q, NOW, S[119])[0].filter(pl.col("si") <= k)
    assert pa.select("security_id", "si", "dv20").equals(pb.select("security_id", "si", "dv20"))


def _f4(rows: list[dict[str, object]]) -> pl.DataFrame:
    return pl.DataFrame(
        rows,
        schema_overrides={"date_of_original_submission": pl.Date, "form": pl.String},
    )


def _f4row(owner: str, shares: float, code: str = "P", line: int = 1) -> dict[str, object]:
    return {
        "issuer_cik": "CIK_A",
        "accession": "0001-23-000001",
        "line_no": line,
        "filer_cik": owner,
        "transaction_code": code,
        "shares": shares,
        "known_at": session_close(S[10]),
        "date_of_original_submission": None,
        "form": "4",
    }


def test_joint_form4_transaction_counts_once() -> None:
    """One 50-share purchase filed for two owners is 50 shares, not 100."""
    f4 = _f4([_f4row("OWNER_1", 50.0), _f4row("OWNER_2", 50.0)])
    args = {"n": 5, "side": "buy", "min_shares": 60.0}
    assert not any(CONDITIONS["insider_net"].build(_ctx(f4=f4), args).to_list())
    two_lines = _f4([_f4row("OWNER_1", 50.0, line=1), _f4row("OWNER_1", 50.0, line=2)])
    assert any(CONDITIONS["insider_net"].build(_ctx(f4=two_lines), args).to_list())


def test_a_4a_with_no_original_date_is_not_counted_as_insider_shares() -> None:
    """The form type says 4/A; `dateOfOriginalSubmission` may be missing (#4107)."""
    f4 = _f4([_f4row("OWNER_1", 100.0)])
    f4 = f4.with_columns(pl.lit("4/A").alias("form"))
    args = {"n": 5, "side": "buy", "min_shares": 0.0}
    assert not any(CONDITIONS["insider_net"].build(_ctx(f4=f4), args).to_list())


def test_with_no_filing_event_the_original_date_still_marks_an_amendment() -> None:
    """A NULL form (no stored event) falls back to `dateOfOriginalSubmission` (#4107)."""
    f4 = _f4([_f4row("OWNER_1", 100.0)]).with_columns(pl.lit(None, pl.String).alias("form"))
    args = {"n": 5, "side": "buy", "min_shares": 0.0}
    assert any(CONDITIONS["insider_net"].build(_ctx(f4=f4), args).to_list())
    amended = f4.with_columns(pl.lit(date(2026, 1, 2)).alias("date_of_original_submission"))
    assert not any(CONDITIONS["insider_net"].build(_ctx(f4=amended), args).to_list())


def test_a_loss_report_replaces_the_earlier_growth_signal() -> None:
    def fact(end: date, value: float, known: datetime) -> dict[str, object]:
        return {
            "security_id": "SEC_A",
            "fact_name": "income",
            "xbrl_tag": "us-gaap:Revenues",
            "period_start": end - timedelta(days=90),
            "period_end": end,
            "period_days": 90,
            "value": value,
            "known_at": known,
        }

    facts = pl.DataFrame(
        [
            fact(date(2018, 3, 31), 100.0, datetime(2018, 5, 1, tzinfo=UTC)),
            fact(date(2018, 6, 30), 100.0, datetime(2018, 8, 1, tzinfo=UTC)),
            fact(date(2019, 3, 31), 150.0, session_close(S[5])),  # +50%
            fact(date(2019, 6, 30), -20.0, session_close(S[12])),  # a loss: growth undefined
        ]
    )
    args = {
        "fact": "income",
        "threshold": 0.2,
        "side": "above",
        "period": "quarter",
        "max_age_days": 400,
    }
    vals = CONDITIONS["fundamental_yoy"].build(_ctx(facts=facts), args).to_list()
    assert vals[11] is True  # the +50% report is the latest known
    assert vals[12] is None and vals[20] is None  # the loss report is latest: unknown


def test_same_date_comparison_dates_follow_the_retained_events() -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn, holdout=S[56])
    res = run_question(
        conn,
        _settings(),
        parse_question(_q(BELOW, "[comparison]\nkind = 'same_date_fail'\n", horizons="5")),
        NOW,
    )
    # only S[50] has a whole 5-session window; later event days are not comparison dates
    assert res.rows[0].same_date_dates <= 1


@pytest.mark.parametrize(
    "text",
    [
        'name = "t"\n[[event]]\ncondition = "price_vs_sma"\nn = 5\nside = "below"\noutcome = 3\n'
        "[outcome]\nhorizons = 5\n",
        _q(BELOW, extra='[universe]\ncommon_only = "false"\n'),
        _q(BELOW, extra='[universe]\nmin_price = "5"\n'),
        _q(BELOW, extra='[universe]\nstart = "2019-01-01"\n'),
        'name = "t"\noutcome = 5\nevent = 3\n',
        'name = "t"\nevent = [1]\n',
        'name = "t"\ncomparison = "x"\n' + BELOW,
    ],
)
def test_question_mistakes_are_refused_not_crashed(text: str) -> None:
    with pytest.raises(QuestionError):
        parse_question(text)


def test_log_numbers_parallel_runs_apart_and_records_the_dates(tmp_path: Path) -> None:
    import threading

    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    cfg = _settings().explore
    rule = LookRule.from_config(cfg)
    res = run_question(conn, _settings(), parse_question(REG + _q(BELOW)), NOW)
    path = tmp_path / "log.jsonl"
    plans: list[Plan] = []

    def go(i: int) -> None:
        # a different cost makes each spec distinct, so none is refused as a duplicate
        q = parse_question(REG + _q(BELOW))
        plans.append(
            append_plan(
                path, now=NOW, text="t", file_hash="h", q=q, cost_bp=float(i), rule=rule, cfg=cfg
            )
        )

    threads = [threading.Thread(target=go, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert sorted(p.look_id for p in plans) == sorted(f"look-{i}" for i in range(1, 9))
    q = parse_question(REG + _q(BELOW))
    append_result(path, now=NOW, plan=plans[0], q=q, result=res, reading=read_look(res.rows, rule))
    entry = read_log(path)[-1]
    assert entry["window"] == [res.window[0].isoformat(), res.window[1].isoformat()]  # type: ignore[union-attr]
    assert entry["last_session"] == res.last_session.isoformat()
    assert "limit_notes" in entry and "holdout_start" in entry


# ---- pre-registered looks (#3784 PR 1) ----


def test_plan_row_is_on_disk_when_the_engine_raises(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    ins = '[[event]]\ncondition = "insider_net"\nn = 5\nside = "buy"\n'
    q = tmp_path / "q.toml"
    text = REG + _q(ins)
    q.write_text(text)
    with pytest.raises(QuestionError, match="sec_forms_read_enabled"):
        run_file(q, _settings(path=str(db)), NOW, None)
    rows = read_log(log_path(db))
    assert [r["kind"] for r in rows] == ["plan"]  # a plan, and no result
    plan = rows[0]
    assert plan["spec_text"] == text
    assert plan["file_sha256"] == hashlib.sha256(text.encode()).hexdigest()
    assert plan["expected_sign"] == "+" and plan["proposer"] == "human"
    assert plan["prompted_by"] is None and plan["look_rule"]["interval_level"] == 0.9  # type: ignore[index]
    assert len(plan["fingerprint"]) == 64  # type: ignore[arg-type]


def test_plan_row_is_written_before_any_store_read(tmp_path: Path) -> None:
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW))
    s = _settings(path=str(tmp_path / "data" / "missing.duckdb"))
    with pytest.raises(Exception):  # noqa: B017  (the store cannot be opened)
        run_file(q, s, NOW, None)
    assert [r["kind"] for r in read_log(log_path(s.store.path))] == ["plan"]


def test_no_fence_configured_means_refusal(tmp_path: Path) -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    s = Settings(_env_file=None, explore={"fence_date": None})
    with pytest.raises(QuestionError, match="no holdout fence"):
        run_question(conn, s, parse_question(_q(BELOW)), NOW)
    # a registered holdout stands in for the config fence
    _populate_holdout(conn, S[56])
    assert run_question(conn, s, parse_question(_q(BELOW)), NOW).last_session == S[55]


def _populate_holdout(conn: duckdb.DuckDBPyConnection, holdout: date) -> None:
    conn.execute(
        "INSERT INTO hypotheses VALUES (1,'h','momentum','t','d','x','{}','y',?,?,?,?,'t')",
        [S[0], holdout, date(2030, 1, 1), KNOWN],
    )


def test_config_fence_clips_reads_and_the_earlier_edge_wins() -> None:
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    s = Settings(_env_file=None, explore={"fence_date": S[70]})
    q = parse_question(_q(BELOW))
    res = run_question(conn, s, q, NOW)
    assert res.last_session == S[69] and "config fence" in res.notes[0]
    assert res.holdout_start == S[70]
    _populate_holdout(conn, S[56])  # registered holdout is earlier than the fence
    res2 = run_question(conn, s, q, NOW)
    assert res2.last_session == S[55] and "holdout start" in res2.notes[0]
    conn.execute("UPDATE hypotheses SET holdout_start = ?", [S[100]])  # fence is earlier now
    assert run_question(conn, s, q, NOW).last_session == S[69]


def test_default_fence_is_2024_and_fence_is_not_hardcoded_in_the_engine() -> None:
    assert Settings(_env_file=None).explore.fence_date == date(2024, 1, 1)


def test_same_spec_is_refused_with_the_prior_result_shown(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    s = _settings(path=str(db))
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, s, NOW, None)
    # same file again, then the same spec renamed under another question with a flipped sign
    with pytest.raises(QuestionError, match=r"duplicate look.*look-1.*label="):
        run_file(q, s, NOW, None)
    q2 = tmp_path / "q2.toml"
    q2.write_text(
        'question_id = "q9"\nexpected_sign = "-"\nproposer = "claude"\n'
        + _q(BELOW, ALL_OTHER).replace('name = "t"', 'name = "renamed"')
    )
    with pytest.raises(QuestionError, match="duplicate look"):
        run_file(q2, s, NOW, None)
    assert [r["kind"] for r in read_log(log_path(db))] == ["plan", "result"]  # refusals log nothing
    run_file(q, s, NOW, 5.0)  # a different spec (cost) is a new look


def test_a_look_that_raised_does_not_block_a_rerun_but_counts(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    ins = '[[event]]\ncondition = "insider_net"\nn = 5\nside = "buy"\n'
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(ins))
    for _ in range(2):
        with pytest.raises(QuestionError, match="sec_forms_read_enabled"):
            run_file(q, _settings(path=str(db)), NOW, None)
    assert len(read_log(log_path(db))) == 2


def test_look_and_follow_up_counts_are_printed_never_refused(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    s = Settings(_env_file=None, store={"path": str(db)})

    def write(cost: int, extra: str = "") -> Path:
        f = tmp_path / f"q{cost}.toml"
        f.write_text(REG + extra + _q(BELOW, ALL_OTHER))
        return f

    outs = [run_file(write(1), s, NOW, 1.0)]
    for i in range(2, 15):  # past the old 12-look and 5-follow-up caps
        outs.append(run_file(write(i, 'prompted_by = "look-1"\n'), s, NOW, float(i)))
    assert "looks under this question: 1 (0 follow-ups)" in outs[0]
    assert "looks under this question: 14 (13 follow-ups)" in outs[-1]
    with pytest.raises(QuestionError, match="duplicate look"):  # duplicates stay refused
        run_file(write(1), s, NOW, 1.0)
    res = [r for r in read_log(log_path(db)) if r["kind"] == "result"]
    assert res[-1]["looks_in_question"] == 14 and res[-1]["followups_in_question"] == 13
    assert all("label" in r and "passed" not in r for r in res)


def test_unregistered_files_are_refused_before_any_row(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    q = tmp_path / "q.toml"
    q.write_text(_q(BELOW, ALL_OTHER))
    with pytest.raises(QuestionError, match=r"pre-registered.*question_id"):
        run_file(q, _settings(path=str(db)), NOW, None)
    assert not log_path(db).exists() or read_log(log_path(db)) == []
    with pytest.raises(QuestionError, match="expected_sign"):
        parse_question('expected_sign = "up"\n' + _q(BELOW))


def _row(**kw: object) -> Row:
    base: dict[str, object] = {
        "horizon": 5,
        "events": 500,
        "dates": 200,
        "independent": 150,
        "blocks": 30,
        "mean_event": 0.01,
        "median_event": 0.01,
        "mean_comparison": 0.0,
        "median_comparison": 0.0,
        "comparison_n": 900,
        "diff": 0.01,
        "se": 0.002,
        "t": 5.0,
        "same_date_diff": 0.01,
        "same_date_t": 3.5,
        "same_date_se": 0.01 / 3.5,
        "same_date_dates": 200,
        "clusters": 30,
        "era_diffs": (0.01, 0.02, 0.005),
        "same_date_clusters": 30,
    }
    return Row(**{**base, **kw})  # type: ignore[arg-type]


RULE = LookRule.from_config(Settings(_env_file=None).explore)
PROMO = PromotionRule.from_config(Settings(_env_file=None).explore)


def test_a_look_is_labelled_never_passed_or_failed() -> None:
    clear = read_look([_row()], RULE)  # diff 0.01, se 0.002: the 90% interval leaves zero
    assert clear.label == INTERESTING
    # t(29) at 95%: 1.6991, not the normal 1.6449 (#3891)
    assert clear.intervals[0]["low"] == pytest.approx(0.01 - 1.6991 * (0.01 / 3.5), abs=1e-5)
    assert clear.intervals[0]["clusters"] == 30
    assert clear.intervals[0]["level"] == 0.90
    assert (
        read_look([_row(same_date_diff=0.001, same_date_se=0.00286)], RULE).label == NOTHING
    )  # interval spans zero
    assert read_look([_row(same_date_diff=-0.01)], RULE).label == INTERESTING  # either sign
    assert read_look([_row(independent=29)], RULE).label == TOO_FEW
    assert read_look([_row(same_date_se=None)], RULE).label == TOO_FEW  # no interval
    assert read_look([], RULE).label == TOO_FEW
    # every horizon must read clearly: one muddy horizon is not interesting
    assert (
        read_look(
            [_row(), _row(horizon=20, same_date_diff=0.0005, same_date_se=0.0025)], RULE
        ).label
        == NOTHING
    )


def test_a_look_without_a_comparison_is_never_interesting() -> None:
    drift = _row(comparison_n=0, mean_comparison=None, median_comparison=None)
    assert read_look([drift], RULE).label == NOTHING  # drift against zero is not an effect


def test_promotion_honours_the_sign_registered_in_the_plan() -> None:
    assert check_promotion(_finding(expected_sign="+"), PROMO) == []
    assert check_promotion(_finding(expected_sign="-"), PROMO)
    assert check_promotion(_finding(expected_sign=None), PROMO) == []  # old rows: none stored


def test_a_zero_same_date_effect_keeps_its_interval() -> None:
    zero = _row(same_date_diff=0.0, same_date_t=0.0, same_date_se=0.002)
    reading = read_look([zero], RULE)
    assert reading.label == NOTHING and reading.intervals[0]["low"] is not None


def test_the_event_floor_applies_without_a_comparison_too() -> None:
    few = _row(comparison_n=0, mean_comparison=None, median_comparison=None, independent=5)
    assert read_look([few], RULE).label == TOO_FEW
    assert read_look([_row(events=0, independent=0)], RULE).label == TOO_FEW


def test_the_plan_row_keeps_the_era_dates(tmp_path: Path) -> None:
    rule = LookRule.from_config(Settings(_env_file=None).explore).as_json()
    assert rule["eras"][0] == ["2016-01-01", "2018-12-31"]  # type: ignore[index]


def test_label_thresholds_come_from_config() -> None:
    loose = LookRule.from_config(
        Settings(
            _env_file=None, explore={"interval_level": 0.5, "label_min_independent": 10}
        ).explore
    )
    r = _row(same_date_diff=0.001, same_date_se=0.00286, independent=15)  # spans zero
    assert read_look([r], loose).label == NOTHING
    assert (
        read_look([_row(same_date_diff=0.003, same_date_se=0.00286, independent=15)], loose).label
        == INTERESTING
    )
    assert (
        read_look([_row(same_date_diff=0.003, same_date_se=0.00286, independent=15)], RULE).label
        == TOO_FEW
    )


def _finding(**kw: object) -> dict[str, object]:
    base: dict[str, object] = {
        "same_date_effect": 0.01,
        "era_signs": [1, 1, -1],
        "by_horizon": [{"horizon": 5, "independent": 150, "same_date_t": 2.1}],
        "intervals": [{"horizon": 5, "clusters": 30}, {"horizon": 20, "clusters": 30}],
    }
    return {**base, **kw}


def test_promotion_is_t_two_with_the_sign_in_a_majority_of_eras() -> None:
    assert check_promotion(_finding(), PROMO) == []  # |t| 2.1 and 2 of 3 eras
    assert check_promotion(
        _finding(by_horizon=[{"horizon": 5, "independent": 150, "same_date_t": 1.9}]), PROMO
    )
    assert check_promotion(_finding(era_signs=[1, -1, -1]), PROMO)  # one of three: no majority
    assert check_promotion(_finding(era_signs=[1, -1]), PROMO)  # half is not a majority
    assert check_promotion(_finding(era_signs=[1, 0, None]), PROMO)
    assert check_promotion(_finding(same_date_effect=-0.01), PROMO)  # t and effect disagree
    assert check_promotion(
        _finding(by_horizon=[{"horizon": 5, "independent": 99, "same_date_t": 3.0}]), PROMO
    )
    two = {"horizon": 20, "independent": 150, "same_date_t": 1.0}
    assert check_promotion(_finding(by_horizon=[_finding()["by_horizon"][0], two]), PROMO)  # type: ignore[index]
    assert check_promotion(_finding(by_horizon=[]), PROMO)


def test_promotion_thresholds_come_from_config() -> None:
    strict = PromotionRule.from_config(
        Settings(
            _env_file=None, explore={"promote_min_abs_t": 3.0, "promote_min_era_share": 0.7}
        ).explore
    )
    assert check_promotion(_finding(), strict)
    assert (
        check_promotion(
            _finding(
                by_horizon=[{"horizon": 5, "independent": 150, "same_date_t": 3.5}],
                era_signs=[1, 1, 1],
            ),
            strict,
        )
        == []
    )


def test_bad_tier_config_is_refused() -> None:
    for bad in ({"interval_level": 1.0}, {"interval_level": 0.0}, {"label_min_independent": 0},
                {"promote_min_abs_t": 0}, {"promote_min_era_share": 1.0}):  # fmt: skip
        with pytest.raises(ValueError):
            Settings(_env_file=None, explore=bad)


def test_engine_reports_same_date_effect_per_era(store: duckdb.DuckDBPyConnection) -> None:
    eras = [(S[0], S[59]), (S[60], S[119])]
    s = Settings(_env_file=None, explore={"eras": eras})
    rows = run_question(store, s, parse_question(_q(BELOW, ALL_OTHER)), NOW).rows
    assert len(rows[0].era_diffs) == 2
    first, second = rows[0].era_diffs
    assert (
        first is not None and second is not None
    )  # A's events in the first era, C's in the second
    # an era with no dates has no effect
    s2 = Settings(_env_file=None, explore={"eras": [(S[0], S[10])]})
    assert run_question(store, s2, parse_question(_q(BELOW, ALL_OTHER)), NOW).rows[0].era_diffs == (
        None,
    )


def test_bad_era_config_is_refused() -> None:
    with pytest.raises(ValueError, match="ordered"):
        Settings(_env_file=None, explore={"eras": [(date(2020, 1, 1), date(2019, 1, 1))]})


def test_fingerprint_ignores_order_of_conditions_horizons_and_zero_cost() -> None:
    a = parse_question(_q(BELOW + BIG_DROP, ALL_OTHER, horizons="5, 20"))
    b = parse_question(_q(BIG_DROP + BELOW, ALL_OTHER, horizons="20, 5"))
    assert a.fingerprint(None) == b.fingerprint(0.0)
    assert a.fingerprint(None) != a.fingerprint(5.0)


def test_legacy_question_fingerprint_is_stable_with_optional_liquidity_rank() -> None:
    source = (
        'name = "legacy fingerprint pin"\n'
        '[[event]]\ncondition = "return"\nn = 5\nthreshold = -0.1\nside = "below"\n'
        '[comparison]\nkind = "all_other"\n'
        "[outcome]\nhorizons = [20]\n"
        "[universe]\nmin_price = 5\ncommon_only = true\n"
    )
    q = parse_question(source)
    assert q.fingerprint(None) == "c8aa29ac98f893252e79dbb8d70e55b9cf6df0431430c261cd087fb313ee9e8c"
    assert "top_n_by_liquidity" not in q.params()["universe"]
    assert parse_question(source + "top_n_by_liquidity = 500\n").fingerprint(None) != q.fingerprint(
        None
    )


def test_fingerprint_ignores_int_float_spelling_and_repeated_horizons() -> None:
    ret = '[[event]]\ncondition = "return"\nn = 1\nthreshold = {}\nside = "below"\n'
    a = parse_question(_q(ret.format("0"), ALL_OTHER, horizons="5, 20, 20"))
    b = parse_question(_q(ret.format("0.0"), ALL_OTHER, horizons="20, 5"))
    assert a.fingerprint(None) == b.fingerprint(None)
    c = parse_question(_q(ret.format("-0.1"), ALL_OTHER, horizons="20, 5"))
    assert a.fingerprint(None) != c.fingerprint(None)


def test_log_tells_a_running_look_from_an_abandoned_one(tmp_path: Path) -> None:
    from datetime import timedelta

    from tradepartner.explore.runner import format_log

    s = _settings(path=str(tmp_path / "data" / "s.duckdb"))
    q = parse_question(REG + _q(BELOW, ALL_OTHER))
    append_plan(
        log_path(s.store.path),
        now=NOW,
        text="t",
        file_hash="h",
        q=q,
        cost_bp=None,
        rule=LookRule.from_config(s.explore),
        cfg=s.explore,
    )
    assert "running (no result yet)" in format_log(s, NOW + timedelta(minutes=59))
    assert "abandoned (no result" in format_log(s, NOW + timedelta(minutes=61))


def test_fingerprint_canonicalises_before_ordering_and_drops_repeated_conditions() -> None:
    ret = '[[event]]\ncondition = "return"\nn = 1\nthreshold = {}\nside = "below"\n'
    a = parse_question(_q(ret.format("-1") + ret.format("-1.5"), ALL_OTHER))
    b = parse_question(_q(ret.format("-1.5") + ret.format("-1.0"), ALL_OTHER))
    c = parse_question(_q(ret.format("-1") + ret.format("-1.0") + ret.format("-1.5"), ALL_OTHER))
    assert a.fingerprint(None) == b.fingerprint(None) == c.fingerprint(None)


# ---- #3826: classification as of the event date, and a delisting return ----

COMMON_ONLY = "[universe]\ncommon_only = true\n"


def _reclassify(conn: duckdb.DuckDBPyConnection, sid: str, kind: str, known: datetime) -> None:
    conn.execute(
        "INSERT INTO classifications VALUES (?,?,?,?,?,?,?,?,?)",
        [sid, 7372, kind, "later_rule", known, known, "edgar", "filing", None],
    )


def test_a_later_reclassification_does_not_change_earlier_events(
    store: duckdb.DuckDBPyConnection,
) -> None:
    before = _run(store, _q(BELOW, ALL_OTHER, extra=COMMON_ONLY)).rows[0]
    # A becomes an ETF long after all of its events (50..53), C after its own (60..63)
    _reclassify(store, "SEC_A", "etf", session_close(S[100]))
    _reclassify(store, "SEC_C", "warrant", session_close(S[110]))
    after = _run(store, _q(BELOW, ALL_OTHER, extra=COMMON_ONLY)).rows[0]
    assert after.events == before.events == 8
    assert after.mean_event == pytest.approx(before.mean_event)
    # comparison rows dated after a reclassification are classified as of their own date
    assert after.comparison_n < before.comparison_n
    assert after.same_date_diff is not None


def test_a_reclassification_applies_from_the_close_it_was_known(
    store: duckdb.DuckDBPyConnection,
) -> None:
    # A is an ETF from the close of S[52]: its events on S[50] and S[51] stand, S[52] and
    # S[53] do not (known at the event close counts)
    _reclassify(store, "SEC_A", "etf", session_close(S[52]))
    r = _run(store, _q(BELOW, extra=COMMON_ONLY)).rows[0]
    assert r.events == 2 + 4


def test_a_name_with_no_classification_known_at_the_event_is_not_common_and_is_counted(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("DELETE FROM classifications WHERE security_id = 'SEC_A'")
    _reclassify(store, "SEC_A", "common", session_close(S[80]))  # known only after its events
    res = _run(store, _q(BELOW, extra=COMMON_ONLY))
    assert res.rows[0].events == 4  # C only
    assert res.rows[0].unclassified == 4
    assert any("no classification known at the event" in n for n in res.notes)
    # without common_only nothing is classified or counted
    assert _run(store, _q(BELOW)).rows[0].unclassified == 0


def _delist_c(conn: duckdb.DuckDBPyConnection, reason: str | None, exchange: str = "NYSE") -> None:
    filed = session_close(S[65]) + timedelta(hours=2)
    conn.execute(
        "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
        "effective_on, known_at, ingested_at, source, provenance) VALUES "
        "('SEC_C', '25', 'Common Stock', ?, ?, ?, ?, ?, 'edgar', 'filing')",
        [exchange, filed, S[66], filed, filed],
    )
    if reason is not None:
        conn.execute(
            "INSERT INTO delisting_reasons VALUES ('SEC_C','25','Common Stock',?,?,?,'8-K','acc',"
            "'eightk_item',?,?,?,'edgar','filing')",
            [exchange, filed, reason, filed, filed, filed],
        )


def test_a_delisted_for_cause_name_inside_the_horizon_gets_the_delisting_value(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _delist_c(store, "performance_failure")
    res = _run(store, _q(BELOW, extra="[universe]\n"))
    r = res.rows[0]
    # C's events at 61..63 exit after its last bar (65): -30% (failure_v1 on NYSE), the one
    # at 60 exits on the last bar itself. A gains 0.5 three times and 0 once.
    assert r.delisted == 3
    assert r.events == 8
    assert r.mean_event == pytest.approx((1.5 + 0.0 + 3 * -0.3 + 0.0) / 8)
    assert any("3 event(s) ... delist" in n or "delist" in n for n in res.notes)


def test_a_delisting_without_a_failure_reason_keeps_the_last_close_but_is_counted(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _delist_c(store, "voluntary_other")
    r = _run(store, _q(BELOW)).rows[0]
    assert r.delisted == 3
    assert r.mean_event == pytest.approx(1.5 / 8)


def test_the_policy_none_is_the_last_close(store: duckdb.DuckDBPyConnection) -> None:
    _delist_c(store, "performance_failure")
    s = Settings(_env_file=None, explore={"delisting_failure_return": "none"})
    r = run_question(store, s, parse_question(_q(BELOW)), NOW).rows[0]
    assert r.mean_event == pytest.approx(1.5 / 8)


def test_a_shock_on_an_exchange_outside_the_policy_map_is_refused(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE listings SET exchange = 'OTC' WHERE security_id = 'SEC_C'")
    _delist_c(store, "performance_failure", exchange="OTC")
    with pytest.raises(QuestionError, match="OTC"):
        _run(store, _q(BELOW))


def test_a_name_whose_bars_stop_with_no_delisting_record_is_not_valued_as_delisted(
    store: duckdb.DuckDBPyConnection,
) -> None:
    res = _run(store, _q(BELOW))  # C's bars stop at 65 but nothing says it delisted
    assert res.rows[0].delisted == 0
    assert any("bars stop" in n and "no delisting record" in n for n in res.notes)


def test_delisting_data_known_after_the_cut_changes_nothing(
    store: duckdb.DuckDBPyConnection,
) -> None:
    base = _run(store, _q(BELOW)).rows[0]
    filed = NOW + timedelta(days=30)
    store.execute(
        "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
        "effective_on, known_at, ingested_at, source, provenance) VALUES "
        "('SEC_C', '25', 'Common Stock', 'NYSE', ?, ?, ?, ?, 'edgar', 'filing')",
        [filed, S[66], filed, filed],
    )
    again = _run(store, _q(BELOW)).rows[0]
    # evidence that arrives only after the read limit: the last close stands, counted
    assert again.mean_event == pytest.approx(base.mean_event) and again.delisted == 0
    assert again.stopped_no_record == 3


def test_the_printed_caveat_no_longer_claims_either_flaw() -> None:
    from tradepartner.explore.log import format_result

    text = format_result(_run_plain(), prior_runs=0, cost_bp=None)
    assert "classified and mapped to filers as of the read limit" not in text
    assert "no delisting return" not in text


def _run_plain():  # type: ignore[no-untyped-def]
    conn = duckdb.connect(":memory:")
    configure_connection(conn)
    schema.init_schema(conn)
    _populate(conn)
    return _run(conn, _q(BELOW))


def test_a_comparison_only_delisted_name_is_valued_like_an_event_name(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """A fires events; C never does but is in the all-other comparison group."""
    only_a = '[[event]]\ncondition = "return"\nn = 1\nthreshold = 0.1\nside = "above"\n'
    base = _run(store, _q(only_a, ALL_OTHER)).rows[0].mean_comparison
    _delist_c(store, "performance_failure")
    r = _run(store, _q(only_a, ALL_OTHER)).rows[0]
    assert r.mean_comparison is not None and base is not None
    assert r.mean_comparison < base and r.comparison_delisted > 0


def test_a_delisting_filed_long_after_the_exit_but_before_the_limit_still_values_it(
    store: duckdb.DuckDBPyConnection,
) -> None:
    filed = session_close(S[110])
    store.execute(
        "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
        "effective_on, known_at, ingested_at, source, provenance) VALUES "
        "('SEC_C', '25', 'Common Stock', 'NYSE', ?, ?, ?, ?, 'edgar', 'filing')",
        [filed, S[110], filed, filed],
    )
    store.execute(
        "INSERT INTO delisting_reasons VALUES ('SEC_C','25','Common Stock','NYSE',?,"
        "'performance_failure','8-K','acc','eightk_item',?,?,?,'edgar','filing')",
        [filed, filed, filed, filed],
    )
    r = _run(store, _q(BELOW)).rows[0]
    assert r.delisted == 3 and r.stopped_no_record == 0
    assert r.mean_event == pytest.approx((1.5 - 0.3 * 3) / 8)


# ---- #3826 review: filing time of day, evidence as of each exit, unused values, policy ----


def _delist_c_at(
    conn: duckdb.DuckDBPyConnection,
    filed: datetime,
    reason: str | None = None,
    reason_known: datetime | None = None,
    exchange: str = "NYSE",
) -> None:
    conn.execute(
        "INSERT INTO delistings (security_id, form, class_title, exchange, filed_at, "
        "effective_on, known_at, ingested_at, source, provenance) VALUES "
        "('SEC_C', '25', 'Common Stock', ?, ?, ?, ?, ?, 'edgar', 'filing')",
        [exchange, filed, S[66], filed, filed],
    )
    if reason is not None:
        known = reason_known or filed
        conn.execute(
            "INSERT INTO delisting_reasons VALUES ('SEC_C','25','Common Stock',?,?,?,'8-K','acc',"
            "'eightk_item',?,?,?,'edgar','filing')",
            [exchange, filed, reason, known, known, known],
        )


def test_a_filing_after_an_exit_session_closes_still_values_that_exit(
    store: duckdb.DuckDBPyConnection,
) -> None:
    # outcome measurement: a holder bears the delisting loss whenever the Form 25 is public
    # (filed after S[66]'s close, still before the read limit)
    _delist_c_at(store, session_close(S[66]) + timedelta(hours=1), "performance_failure")
    res = _run(store, _q(BELOW))
    r = res.rows[0]
    assert r.delisted == 3 and r.stopped_no_record == 0
    assert r.mean_event == pytest.approx((1.5 + 0.0 - 0.3 * 3) / 8)
    assert any("valued from everything known by the read limit" in n for n in res.notes)


def test_a_reason_learned_after_an_exit_still_values_that_exit(
    store: duckdb.DuckDBPyConnection,
) -> None:
    _delist_c_at(
        store,
        session_close(S[65]) + timedelta(hours=2),
        "performance_failure",
        reason_known=session_close(S[67]),
    )
    r = _run(store, _q(BELOW)).rows[0]
    assert r.delisted == 3
    assert r.mean_event == pytest.approx((1.5 + 0.0 - 0.3 * 3) / 8)


def test_merger_terms_known_by_the_limit_value_every_exit(
    store: duckdb.DuckDBPyConnection,
) -> None:
    filed = session_close(S[65]) + timedelta(hours=2)
    _delist_c_at(store, filed, "merger_acquisition")
    late = session_close(S[67])
    store.execute(
        "INSERT INTO mergers (security_id, kind, acquirer_security_id, acquiree_symbol, "
        "acquiree_cusip, acquirer_symbol, acquirer_cusip, share_ratio, cash_per_share, "
        "effective_date, process_date, payable_date, source_action_id, known_at, ingested_at, "
        "source, provenance) VALUES ('SEC_C','cash',NULL,'C','1','Q','2',NULL,16.0,?,?,NULL,"
        "'m1',?,?,'alpaca','action')",
        [S[66], S[66], late, late],
    )
    r = _run(store, _q(BELOW)).rows[0]
    # $16 cash against the raw last close of 8 on all three exits after the last bar
    assert r.mean_event == pytest.approx((1.5 + 0.0 + 3 * 1.0) / 8)


def test_a_value_no_outcome_reads_never_refuses_the_question(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE listings SET exchange = 'OTC' WHERE security_id = 'SEC_C'")
    _delist_c(store, "performance_failure", exchange="OTC")
    # horizon 1: every window ends on or before C's last bar, so nothing is valued
    assert _run(store, _q(BELOW, horizons="1")).rows[0].events == 8
    # vol_change never reads the delisting value
    vol = _q(BELOW).replace("[outcome]", "[outcome]\nkind = 'vol_change'")
    assert _run(store, vol).rows[0].events > 0
    with pytest.raises(QuestionError, match="OTC"):
        _run(store, _q(BELOW))  # horizon 5 crosses the last bar: refused, as before


def test_the_delisting_policy_is_part_of_the_look(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, _settings(path=str(db)), NOW, None)
    other = Settings(
        _env_file=None,
        store={"path": str(db)},
        explore={"delisting_failure_return": "severe_v1"},
    )
    run_file(q, other, NOW, None)  # a different policy is a different look, not a duplicate
    with pytest.raises(QuestionError, match="duplicate look"):
        run_file(q, other, NOW, None)
    plans = [r for r in read_log(log_path(db)) if r.get("kind") == "plan"]
    assert [p["parameters"]["delisting_failure_return"] for p in plans] == [
        "failure_v1",
        "severe_v1",
    ]


# ---- #3831: every forward-return look also reports its result under the other policy ----


def test_every_forward_return_look_also_reports_the_other_policy(
    store: duckdb.DuckDBPyConnection,
) -> None:
    from tradepartner.explore.log import format_result

    # C's exits after its last bar carry no failure reason (`unknown`): failure_v1 keeps
    # the last close, severe_v1 shocks it -0.55 on NYSE. The three delisted exits each
    # move by -0.55 of an entry of 8 (see the neighbouring failure_v1 test).
    _delist_c(store, None)
    res = _run(store, _q(BELOW))
    r = res.rows[0]
    assert r.delisted == 3 and r.events == 8
    assert r.mean_event == pytest.approx(1.5 / 8)
    assert r.other_policy == "severe_v1"
    assert r.mean_event_other == pytest.approx((1.5 - 0.55 * 3) / 8)
    text = format_result(res, prior_runs=0, cost_bp=None)
    assert "severe_v1" in text and "failure shock" in text
    assert any("severe_v1" in n for n in res.other_policy_notes)


def test_the_other_delisting_policy_is_part_of_the_same_look(tmp_path: Path) -> None:
    db = _file_store(tmp_path)
    q = tmp_path / "q.toml"
    q.write_text(REG + _q(BELOW, ALL_OTHER))
    run_file(q, _settings(path=str(db)), NOW, None)
    rows = read_log(log_path(db))
    assert [r["kind"] for r in rows] == ["plan", "result"]  # one look, not two
    head = rows[1]["headline"][0]  # type: ignore[index]
    assert head["other_policy"] == "severe_v1"
    assert "other_policy" in head and "mean_event_other" in head


def test_a_comparison_only_policy_change_is_printed(store: duckdb.DuckDBPyConnection) -> None:
    """C never events but is an `all_other` comparison; its exits end after the last event
    window, so the other policy moves the comparison (and both differences), and at
    horizon 2 nothing else in the table: the report must still show it (#3856, Greptile
    on log.py)."""
    from tradepartner.explore.log import format_result

    _delist_c(store, "unknown")  # failure_v1 keeps the last close, severe_v1 shocks NYSE -0.55
    res = _run(store, _q(BELOW, ALL_OTHER, horizons="2, 5"))
    r2, r5 = res.rows
    # horizon 2: every event exits on or before C's last bar, so no event is valued, but
    # C's 2-session exits after it are
    assert r2.delisted == 0 and r2.events == 8
    assert r2.mean_event == r2.mean_event_other
    assert r2.mean_comparison_other is not None and r2.mean_comparison is not None
    assert r2.mean_comparison_other != r2.mean_comparison
    assert r2.diff_other is not None and r2.diff_other != r2.diff
    head2 = (
        f"h2 event mean {_bp(r2.mean_event)} comparison mean "
        f"{_bp(r2.mean_comparison_other)} difference {_bp(r2.diff_other)}"
    )
    assert any(head2 in n for n in res.other_policy_notes)
    # horizon 5 shows both: the three event exits and the one comparison exit after the bar
    assert r5.delisted == 3 and r5.comparison_delisted == 1
    assert r5.mean_event_other == pytest.approx((1.5 - 0.55 * 3) / 8)
    assert r5.mean_comparison_other != r5.mean_comparison
    assert r5.diff_other is not None and r5.diff_other != r5.diff
    text = format_result(res, prior_runs=0, cost_bp=None)
    assert "comparison under severe_v1: mean" in text
    assert f"difference {_bp(r5.diff_other)}  t {r5.t_other:.2f}" in text


def _bp(x: float | None) -> str:
    return "n/a" if x is None or x != x else f"{x * 1e4:+.1f}bp"


@pytest.mark.parametrize("known_before", [False, True])
def test_split_changes_a_flag_only_when_known_by_the_event(
    store: duckdb.DuckDBPyConnection, known_before: bool
) -> None:
    from tradepartner.explore.engine import event_flags, load

    q = parse_question(_q(BIG_DROP))
    before = load(store, _settings(), q, NOW, S[119])
    original = event_flags(before, q)[0][before.p["security_id"].to_list().index("SEC_A") + 50]
    assert original
    known = session_close(S[49] if known_before else S[51])
    store.execute(
        "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ["SEC_A", "split", S[50], 2.0, None, "split-50", False, known, known, "alpaca", "action"],
    )
    after = load(store, _settings(), q, NOW, S[119])
    changed = event_flags(after, q)[0][after.p["security_id"].to_list().index("SEC_A") + 50]
    assert changed is (not known_before)


def test_late_bar_revision_is_counted_in_look_notes(store: duckdb.DuckDBPyConnection) -> None:
    late = session_close(S[60])
    store.execute(
        "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ["SEC_A", S[50], 7.0, 7.0, 7.0, 7.0, 1_000_000, late, late, "alpaca", "bar"],
    )
    result = _run(store, _q(BIG_DROP))
    assert any("1 event flags use late bar corrections" in note for note in result.notes)


def test_top_liquidity_rank_tracks_other_names_late_bars(
    store: duckdb.DuckDBPyConnection,
) -> None:
    store.execute("UPDATE prices_daily SET volume = 2000000 WHERE security_id = 'SEC_A'")
    late = session_close(S[60])
    store.execute(
        "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ["SEC_B", S[45], 10.0, 10.0, 10.0, 10.0, 1_100_000, late, late, "alpaca", "bar"],
    )
    q = _q(
        BIG_DROP,
        extra="[universe]\ncommon_only = true\ntop_n_by_liquidity = 1\nmin_price = 5\n",
    )
    result = _run(store, q)
    assert result.rows[0].events == 1
    assert any("1 event flags use late bar corrections" in note for note in result.notes)


def test_crossing_spacing_carries_late_bar_dependency_forward(
    store: duckdb.DuckDBPyConnection,
) -> None:
    # A late correction erases the crossing at S50. The next one at S80 survives, well
    # past every price window (20-bar liquidity included); only its spacing state sees S50.
    store.execute(
        "UPDATE prices_daily SET open=10, high=10, low=10, close=10 "
        "WHERE security_id='SEC_A' AND session BETWEEN ? AND ?",
        [S[51], S[79]],
    )
    store.execute(
        "UPDATE prices_daily SET open=8, high=8, low=8, close=8 "
        "WHERE security_id='SEC_A' AND session=?",
        [S[80]],
    )
    late = session_close(S[60])
    store.execute(
        "INSERT INTO prices_daily VALUES (?,?,?,?,?,?,?,?,?,?,?)",
        ["SEC_A", S[50], 10.0, 10.0, 10.0, 10.0, 1_000_000, late, late, "alpaca", "bar"],
    )
    crossing = (
        '[[event]]\ncondition = "first_crossing_return"\nn = 1\nthreshold = -0.1\n'
        "spacing = 3\nmin_price = 0\nmin_median_dollar_volume = 0\n"
    )
    result = _run(store, _q(crossing, ALL_OTHER))
    assert any("1 event flags use late bar corrections" in note for note in result.notes)


def test_bulk_loaded_bar_is_not_counted_as_a_correction(
    store: duckdb.DuckDBPyConnection,
) -> None:
    stamp = session_close(S[60])
    store.execute(
        "UPDATE prices_daily SET known_at = ?, ingested_at = ? "
        "WHERE security_id = 'SEC_A' AND session = ?",
        [stamp, stamp, S[50]],
    )
    result = _run(store, _q(BIG_DROP))
    assert any("0 event flags use late bar corrections" in note for note in result.notes)


def test_retyped_action_revision_is_kept_to_retire_an_old_split(
    store: duckdb.DuckDBPyConnection,
) -> None:
    from tradepartner.store.asof import _adjustment_events_as_of

    for kind, known in (("split", session_close(S[49])), ("other", session_close(S[51]))):
        store.execute(
            "INSERT INTO corporate_actions VALUES (?,?,?,?,?,?,?,?,?,?,?)",
            [
                "SEC_A",
                kind,
                S[50],
                2.0,
                None,
                "retyped-50",
                False,
                known,
                known,
                "alpaca",
                "action",
            ],
        )
    actions = _adjustment_events_as_of(store, NOW, _settings())
    found = actions.filter(pl.col("source_action_id") == "retyped-50")
    assert found["action_type"].to_list() == ["split", "other"]
    assert found["factor"].to_list() == [0.5, None]


def test_same_spec_rerun_has_same_fingerprint(tmp_path: Path) -> None:
    fingerprints = []
    for name in ("first", "rerun"):
        directory = tmp_path / name
        directory.mkdir()
        db = _file_store(directory)
        spec = directory / "question.toml"
        spec.write_text(REG + _q(BIG_DROP))
        run_file(spec, _settings(path=str(db)), NOW, None)
        plan = next(row for row in read_log(log_path(db)) if row.get("kind") == "plan")
        fingerprints.append(plan["fingerprint"])
    assert fingerprints[0] == fingerprints[1]


@pytest.mark.parametrize(
    ("key", "new"),
    [
        ("PASS_MIN_ABS_T", "promote_min_abs_t"),
        ("PASS_MIN_INDEPENDENT", "promote_min_independent"),
        ("MAX_LOOKS_PER_QUESTION", "never capped"),
        ("MAX_FOLLOWUPS_PER_QUESTION", "never capped"),
    ],
)
def test_deprecated_explore_env_keys_warn_and_are_ignored(
    key: str, new: str, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    monkeypatch.setattr("tradepartner.config._WARNED_EXPLORE_KEYS", set())
    monkeypatch.setenv(f"EXPLORE__{key}", "987")
    with caplog.at_level("WARNING"):
        s = Settings(_env_file=None)
    assert s.explore == Settings(_env_file=None, explore={}).explore.model_copy()
    text = " ".join(r.getMessage() for r in caplog.records)
    assert key.lower() in text and new in text and "987" not in text  # name, never the value
    assert text.count(key.lower()) == 1


def test_deprecated_explore_keys_in_an_env_file_warn_and_are_ignored(
    tmp_path: Path, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr("tradepartner.config._WARNED_EXPLORE_KEYS", set())
    env = tmp_path / ".env"
    env.write_text("EXPLORE__PASS_MIN_ABS_T=3\nEXPLORE__MAX_LOOKS_PER_QUESTION=12\n")
    with caplog.at_level("WARNING"):
        s = Settings(_env_file=env)
    assert s.explore.promote_min_abs_t == 2.0
    assert "pass_min_abs_t" in caplog.text and "max_looks_per_question" in caplog.text


def test_the_other_policy_that_cannot_value_an_exit_says_so_in_notes_and_stays_visible(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """Configured `failure_v1`, other `severe_v1`: ARCA appears in no version's shock map,
    so `severe_v1` cannot value C's event exits and keeps their last close. That caveat
    is never a refusal, the line saying so is printed and logged, and `severe_v1`'s own
    numbers are shown (#3856, quant-auditor rounds 2 and 3)."""
    from tradepartner.explore.log import format_result

    store.execute("UPDATE listings SET exchange = 'ARCA' WHERE security_id = 'SEC_C'")
    _delist_c(store, "unknown", exchange="ARCA")
    res = run_question(store, _settings(), parse_question(_q(BELOW, ALL_OTHER)), NOW)
    r = res.rows[0]
    assert r.other_policy == "severe_v1"
    assert r.delisted == 3 and r.mean_event == pytest.approx(1.5 / 8)  # failure_v1: no shock
    assert r.mean_event_other == pytest.approx(1.5 / 8)  # severe_v1: the last close
    assert any("cannot value every exit" in n and "ARCA" in n for n in res.other_policy_notes), (
        res.other_policy_notes
    )
    text = format_result(res, prior_runs=0, cost_bp=None)
    assert "cannot value every exit" in text  # the caveat is printed, not hidden
    assert "  under severe_v1: mean" in text  # and the other policy's table line too
    assert "comparison under severe_v1: mean" in text


def _flags_and_result(
    conn: duckdb.DuckDBPyConnection, settings: Settings, q: Question, t: datetime, cut: date
) -> tuple[pl.DataFrame, pl.Series, Result]:
    """(`p` with `ev`, its flags, the full result) of `q` read as of the close of `cut`."""
    from tradepartner.explore.engine import event_flags, load

    ld = load(conn, settings, q, t, cut)
    ev = event_flags(ld, q)[0]
    return ld.ctx.p.with_columns(ev.alias("ev")), ev, run_question(conn, settings, q, t)


def test_a_predecessors_correction_counts_under_its_successor_and_moves_no_flag(
    chain_fixture_store: duckdb.DuckDBPyConnection,
) -> None:
    from tradepartner.explore.engine import load
    from tradepartner.store.db import insert_row

    predecessor, successor = "0001000010", "0001000011"
    t, cut = datetime(2020, 4, 2, 20, 0, tzinfo=UTC), date(2020, 4, 1)
    settings = Settings(_env_file=None, explore={"fence_date": cut})
    q = parse_question(_q(BELOW))
    before_p, before_ev, before = _flags_and_result(chain_fixture_store, settings, q, t, cut)
    assert before_ev.any()  # the question has flags to count
    bar = chain_fixture_store.execute(
        "SELECT max(session), arg_max(close, session) FROM prices_daily WHERE security_id = ?",
        [predecessor],
    ).fetchone()
    assert bar is not None and bar[0] is not None
    day, close = bar
    # more than the grace later, but still known by the close read
    revision = session_close(day + timedelta(days=20))
    assert revision < t
    insert_row(
        chain_fixture_store,
        "prices_daily",
        {
            "security_id": predecessor,
            "session": day,
            "open": close,
            "high": close,
            "low": close,
            "close": close,
            "volume": 1_000_000,
            "known_at": revision,
            "ingested_at": revision,
            "source": "alpaca",
            "provenance": "bar",
        },
    )
    after_p, after_ev, after = _flags_and_result(chain_fixture_store, settings, q, t, cut)
    late = load(chain_fixture_store, settings, q, t, cut, outcomes=True).late_bars
    # every chained read files the predecessor's bar under the successor, so does the count
    assert (successor, day) in late
    assert (predecessor, day) not in late
    assert after_ev.equals(before_ev)  # a diagnostic only: no flag moves
    assert after_p.select("rid", "security_id", "session", "ev").equals(
        before_p.select("rid", "security_id", "session", "ev")
    )  # and no bar it selects on does
    assert after.rows == before.rows  # and no outcome does


def _split_with_volume(
    conn: duckdb.DuckDBPyConnection, sid: str, ex: int, known: int, volume_after: int
) -> None:
    """A 2-for-1 split of `sid` on `S[ex]` known at `S[known]`'s close: raw closes from the
    ex-date halve (the adjusted series is unchanged) and raw volume becomes `volume_after`."""
    conn.execute(
        "UPDATE prices_daily SET open = open / 2, high = high / 2, low = low / 2, "
        "close = close / 2, volume = ? WHERE security_id = ? AND session >= ?",
        [volume_after, sid, S[ex]],
    )
    at = session_close(S[known])
    conn.execute(
        "INSERT INTO corporate_actions (security_id, action_type, ex_date, ratio_or_amount, "
        "source_action_id, cancelled, known_at, ingested_at, source, provenance) "
        "VALUES (?, 'split', ?, 2.0, ?, FALSE, ?, ?, 'test', 'action')",
        [sid, S[ex], f"split-{sid}", at, at],
    )


def test_rel_volume_is_read_on_the_split_basis_through_a_run(
    store: duckdb.DuckDBPyConnection,
) -> None:
    """#3869: B splits 2-for-1 on S[80] (known at S[70]) and its raw volume doubles, the
    same trading on the new share basis: no rel_volume event. Raw volume read 2 (S[80])
    and 1.67 (S[81]) against 1.5."""
    _split_with_volume(store, "SEC_B", 80, 70, 2_000_000)
    vol = '[[event]]\ncondition = "rel_volume"\nn = 5\nmultiple = 1.5\n'
    assert _run(store, _q(vol)).rows[0].events == 0


def test_the_jump_guard_makes_a_guarded_look_a_different_look() -> None:
    """#4169: the look fingerprint records the guard and the list; an off guard is the old one."""
    from tradepartner.config import JumpGuardConfig
    from tradepartner.store.jump_guard import identity

    q = parse_question(_q(BELOW))
    on = identity(JumpGuardConfig())
    off = identity(JumpGuardConfig(enabled=False))
    assert q.fingerprint(None, "none", on) != q.fingerprint(None, "none")
    assert q.fingerprint(None, "none", off) == q.fingerprint(None, "none")
    other = identity(JumpGuardConfig(trailing_sessions=100))
    assert q.fingerprint(None, "none", on) != q.fingerprint(None, "none", other)
