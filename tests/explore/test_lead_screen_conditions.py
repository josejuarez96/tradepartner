"""Point-in-time checks for the falling-stock, rising-market lead screen."""

from dataclasses import replace
from datetime import UTC, datetime, timedelta
from pathlib import Path
from unittest.mock import Mock

import polars as pl

from tradepartner.discovery.screens import ScreenError, _lookback_start, load_screen, parse_screen
from tradepartner.explore.conditions import CONDITIONS, Ctx
from tradepartner.explore.engine import _EventPrices, eligibility
from tradepartner.explore.spec import Question, Universe

_first_crossing_return = CONDITIONS["first_crossing_return"].build
_had_event = CONDITIONS["had_event"].build
_spy_return = CONDITIONS["spy_return"].build


def _ctx(stock: list[float]) -> Ctx:
    rows = []
    for sid, closes in (("stock", stock), ("spy", [100.0, 101, 102, 103, 104, 105])):
        for si, close in enumerate(closes):
            rows.append((sid, si, close, close, 2_000_000.0))
    p = pl.DataFrame(rows, schema=["security_id", "si", "close", "rclose", "dv20"], orient="row")
    p = p.with_columns(
        pl.Series("rid", range(p.height)),
        pl.Series(
            "session",
            [
                (datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=i)).date()
                for i in list(range(len(stock))) + list(range(6))
            ],
        ),
        pl.Series("volume", [1000.0] * p.height),
        pl.Series(
            "cl",
            [
                datetime(2020, 1, 1, tzinfo=UTC) + timedelta(days=i)
                for i in list(range(len(stock))) + list(range(6))
            ],
        ),
    )
    return Ctx(
        p, p.select("si", "cl").unique(), "spy", pl.DataFrame({"security_id": [], "cik": []})
    )


def test_first_crossing_and_market_rise() -> None:
    ctx = _ctx([100, 100, 100, 70, 65, 60])
    args = {
        "n": 2,
        "threshold": -0.25,
        "spacing": 2,
        "min_price": 5,
        "min_median_dollar_volume": 1_000_000,
    }
    crossing = _first_crossing_return(ctx, args).to_list()
    market = _spy_return(ctx, {"n": 2, "threshold": 0, "side": "above"}).to_list()
    assert crossing[:6] == [None, None, None, True, False, False]
    assert market[3] is True


def test_future_bars_cannot_change_earlier_crossing() -> None:
    args = {
        "n": 2,
        "threshold": -0.25,
        "spacing": 2,
        "min_price": 5,
        "min_median_dollar_volume": 1_000_000,
    }

    def vintage_ctx(stock: list[float]) -> Ctx:
        ctx = _ctx(stock)
        raw = ctx.p.select("security_id", "session", "close", "volume")
        return replace(ctx, price_windows=_EventPrices(ctx.p, raw, pl.DataFrame()))

    original = _first_crossing_return(vintage_ctx([100, 100, 100, 70, 65, 60]), args).to_list()
    revised_future = _first_crossing_return(
        vintage_ctx([100, 100, 100, 70, 1000, 1000]), args
    ).to_list()
    assert original[:4] == revised_future[:4]


def test_spacing_and_ineligible_crossings() -> None:
    args = {
        "n": 2,
        "threshold": -0.25,
        "spacing": 2,
        "min_price": 5,
        "min_median_dollar_volume": 1_000_000,
    }
    ctx = _ctx([100, 100, 100, 70, 100, 50])
    # The second qualifying crossing is two sessions later, so the first suppresses it.
    assert _first_crossing_return(ctx, args).to_list()[3:6] == [True, False, False]
    # An illiquid crossing does not start the cooldown; the later one remains eligible.
    dv = ctx.p["dv20"].to_list()
    dv[3] = 100_000.0
    illiquid = replace(ctx, p=ctx.p.with_columns(pl.Series("dv20", dv)))
    assert _first_crossing_return(illiquid, args).to_list()[3:6] == [False, False, True]
    # The same principle applies to a crossing below the campaign's price floor.
    low_price = _ctx([100, 100, 100, 4, 100, 75])
    price_args = {**args, "n": 1}
    assert _first_crossing_return(low_price, price_args).to_list()[3:6] == [False, False, True]


def test_crossing_screens_pin_a_bounded_lookback() -> None:
    from tradepartner.calendar import all_sessions

    day = datetime(2026, 12, 4, tzinfo=UTC).date()
    now = datetime(2026, 12, 5, tzinfo=UTC)
    for name in ("f-14", "f-15"):
        spec = load_screen(Path(f"docs/research/screens/{name}.toml"))
        assert spec.lookback_sessions == 504
        conn = Mock()
        start = _lookback_start(conn, spec, day, now)
        sessions = [d for d in all_sessions() if d <= day]
        assert start == sessions[-(504 + 30)]
        conn.execute.assert_not_called()


def test_crossing_eligibility_must_match_universe() -> None:
    import pytest

    raw = Path("docs/research/screens/f-14.toml").read_bytes()
    with pytest.raises(ScreenError, match="eligibility must match"):
        parse_screen(
            raw.replace(
                b"min_median_dollar_volume = 1_000_000\n\n[[event]]",
                b"min_median_dollar_volume = 2_000_000\n\n[[event]]",
            )
        )


def test_had_f14_event_uses_inclusive_spy_session_lookback() -> None:
    ctx = _ctx([100, 100, 100, 70, 70, 70])
    args = {
        "source": "f-14",
        "n": 2,
        "crossing_n": 2,
        "threshold": -0.25,
        "spacing": 2,
        "market_threshold": 0,
        "min_price": 5,
        "min_median_dollar_volume": 1_000_000,
    }
    assert _had_event(ctx, args).to_list()[:6] == [None, None, None, True, True, True]
    changed = _ctx([100, 100, 100, 70, 1000, 1000])
    assert _had_event(ctx, args).to_list()[:4] == _had_event(changed, args).to_list()[:4]
    assert _had_event(_ctx([100, 90]), args).to_list()[:2] == [None, None]


def test_had_f14_event_price_windows_do_not_look_ahead() -> None:
    args = {
        "source": "f-14",
        "n": 2,
        "crossing_n": 2,
        "threshold": -0.25,
        "spacing": 2,
        "market_threshold": 0,
        "min_price": 5,
        "min_median_dollar_volume": 1_000_000,
    }

    def vintage(stock: list[float]) -> Ctx:
        ctx = _ctx(stock)
        raw = ctx.p.select("security_id", "session", "close", "volume")
        return replace(ctx, price_windows=_EventPrices(ctx.p, raw, pl.DataFrame()))

    first = _had_event(vintage([100, 100, 100, 70, 70, 70]), args).to_list()
    changed_future = _had_event(vintage([100, 100, 100, 70, 1000, 1000]), args).to_list()
    assert first[:4] == changed_future[:4]


def test_f15_screen_parses_top_500_avoid_rule() -> None:
    import pytest

    raw = Path("docs/research/screens/f-15.toml").read_bytes()
    spec = parse_screen(raw)
    assert spec.question.expected_sign == -1
    assert spec.question.universe.top_n_by_liquidity == 500
    assert spec.question.event[0].params["n"] == 120
    with pytest.raises(ScreenError, match="top_n_by_liquidity"):
        parse_screen(raw.replace(b"top_n_by_liquidity = 500", b"top_n_by_liquidity = 0"))


def test_top_n_liquidity_ranks_only_eligible_common_stocks() -> None:
    p = pl.DataFrame(
        {
            "security_id": ["a", "b", "c", "etf", "cheap"],
            "session": [datetime(2020, 1, 1, tzinfo=UTC).date()] * 5,
            "rclose": [10.0, 10.0, 10.0, 10.0, 4.0],
            "dv20": [5_000_000.0, 4_000_000.0, 3_000_000.0, 9_000_000.0, 8_000_000.0],
            "jbad": [False] * 5,
        }
    )
    q = Question(
        name="rank",
        event=(),
        comparison_kind=None,
        comparison=(),
        outcome="excess_spy",
        horizons=(20,),
        universe=Universe(
            min_price=5, min_median_dollar_volume=1_000_000, common_only=True, top_n_by_liquidity=2
        ),
    )
    selected = p.filter(eligibility(q, [], ["a", "b", "c", "cheap"]))["security_id"].to_list()
    assert selected == ["a", "b"]
    future = pl.DataFrame(
        {
            "security_id": ["c"],
            "session": [datetime(2020, 1, 2, tzinfo=UTC).date()],
            "rclose": [10.0],
            "dv20": [100_000_000.0],
            "jbad": [False] * 1,
        }
    )
    with_future = pl.concat([p, future]).filter(eligibility(q, [], ["a", "b", "c", "cheap"]))
    assert (
        with_future.filter(pl.col("session") == datetime(2020, 1, 1, tzinfo=UTC).date())[
            "security_id"
        ].to_list()
        == selected
    )


def test_top_n_liquidity_tie_breaks_by_security_id() -> None:
    day = datetime(2020, 1, 1, tzinfo=UTC).date()
    p = pl.DataFrame(
        {
            "security_id": ["b", "a"],
            "session": [day, day],
            "rclose": [10.0, 10.0],
            "dv20": [5_000_000.0, 5_000_000.0],
            "jbad": [False] * 2,
        }
    )
    q = Question(
        name="rank",
        event=(),
        comparison_kind=None,
        comparison=(),
        outcome="excess_spy",
        horizons=(20,),
        universe=Universe(top_n_by_liquidity=1),
    )
    for order in (p, p.reverse()):
        assert order.filter(eligibility(q, [], None))["security_id"].to_list() == ["a"]


def test_crossings_before_the_anchor_do_not_settle_a_name() -> None:
    from tradepartner.explore.conditions import unsynced_crossing_names

    closes = [10.0] * 40
    closes[3:5] = [7.0, 10.0]  # a crossing in the warm-up rows of a short window
    closes[30:32] = [7.0, 10.0]  # within spacing of the anchor: still unsynced
    ctx = _ctx(closes)
    a = {"n": 1, "threshold": -0.25, "spacing": 20, "min_price": 5, "min_median_dollar_volume": 0}
    assert unsynced_crossing_names(ctx, a, 10) == ["stock"]
