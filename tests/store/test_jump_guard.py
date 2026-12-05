"""The research jump guard (#4169): fake jumps dropped, genuine moves and matched splits kept."""

from __future__ import annotations

from datetime import date

import polars as pl

from tradepartner.calendar import all_sessions
from tradepartner.config import JumpGuardConfig, Settings
from tradepartner.store.jump_guard import (
    confirm_with_shares,
    drop_windows_with_jump,
    flagged_days,
    flagged_name_months,
    jump_days,
    mark_panel,
)

CFG = JumpGuardConfig()
S = [d for d in all_sessions() if d >= date(2019, 1, 2)][:80]
NO_SPLITS = pl.DataFrame(
    schema={"security_id": pl.Utf8, "ex_date": pl.Date, "ratio_or_amount": pl.Float64}
)


def _bars(sid: str, closes: list[float]) -> pl.DataFrame:
    return pl.DataFrame({"security_id": sid, "session": S[: len(closes)], "close": closes})


def _splits(sid: str, day: date, ratio: float) -> pl.DataFrame:
    return pl.DataFrame({"security_id": [sid], "ex_date": [day], "ratio_or_amount": [ratio]})


def test_defaults_come_from_config() -> None:
    assert Settings().jump_guard == CFG
    assert (CFG.up_jump, CFG.down_jump, CFG.round_tolerance) == (1.0, -0.6, 0.06)


def test_two_for_one_jump_without_a_stored_split_is_flagged() -> None:
    bars = _bars("A", [10.0] * 30 + [20.0] * 30)  # raw ratio 2.0 on day 30, no split stored
    out = jump_days(bars, NO_SPLITS, CFG)
    assert out["session"].to_list() == [S[30]]
    assert out["kind"].to_list() == ["missing_split"]
    months = flagged_name_months(bars, NO_SPLITS, CFG)
    assert months.rows() == [("A", S[30].replace(day=1))]


def test_reverse_jump_down_near_one_over_k_is_flagged() -> None:
    bars = _bars("A", [20.0] * 30 + [5.1] * 30)  # ratio 0.255, near 1/4, below -60%
    assert jump_days(bars, NO_SPLITS, CFG)["kind"].to_list() == ["missing_split"]


def test_genuine_150_percent_day_is_kept() -> None:
    bars = _bars("A", [10.0] * 30 + [25.0] * 30)  # ratio 2.5, not near an integer
    assert jump_days(bars, NO_SPLITS, CFG).is_empty()
    assert flagged_name_months(bars, NO_SPLITS, CFG).is_empty()


def test_a_stored_split_that_matches_is_kept() -> None:
    bars = _bars("A", [10.0] * 30 + [5.0] * 30)  # 1:2 reverse? raw halves, a 2-for-1 split
    assert jump_days(bars, _splits("A", S[30], 2.0), CFG).is_empty()
    up = _bars("A", [10.0] * 30 + [20.0] * 30)  # 1-for-2 reverse split, ratio 0.5
    assert jump_days(up, _splits("A", S[30], 0.5), CFG).is_empty()


def test_a_stored_split_that_disagrees_by_two_times_is_flagged() -> None:
    bars = _bars("A", [10.0] * 30 + [1.0] * 30)  # raw falls 10x, the split says 2x
    out = jump_days(bars, _splits("A", S[30], 2.0), CFG)
    assert out["kind"].to_list() == ["split_mismatch"]
    assert out["split_ratio"].to_list() == [2.0]


def test_a_split_on_a_missing_bar_day_belongs_to_the_next_bar() -> None:
    closes = [10.0] * 30 + [5.0] * 30
    bars = _bars("A", closes)
    assert not jump_days(bars, _splits("A", S[29], 2.0), CFG).is_empty()  # wrong day
    nobar = bars.filter(pl.col("session") != S[30])  # ex-date S[30] has no bar
    assert jump_days(nobar, _splits("A", S[30], 2.0), CFG).is_empty()


def test_disabled_guard_flags_nothing() -> None:
    bars = _bars("A", [10.0] * 30 + [20.0] * 30)
    assert flagged_name_months(
        bars, NO_SPLITS, CFG.model_copy(update={"enabled": False})
    ).is_empty()


def test_no_look_ahead_month_flags_use_only_data_known_by_month_end() -> None:
    closes = [10.0] * 30 + [20.0] * 10 + [20.0] * 40  # jump on day 30; a later split on day 60
    bars = _bars("A", closes)
    splits = _splits("A", S[60], 2.0)  # unknown (not yet stored) at the end of month m
    m_end = max(d for d in S if d.replace(day=1) == S[30].replace(day=1))
    known_bars = bars.filter(pl.col("session") <= m_end)
    known_splits = splits.filter(pl.col("ex_date") <= m_end)
    cut = jump_days(known_bars, known_splits, CFG)
    full = jump_days(bars, NO_SPLITS, CFG).filter(pl.col("session") <= m_end)
    assert cut.equals(full) and cut.height == 1
    # appending later bars never moves an earlier flag
    longer = jump_days(bars, splits.head(0), CFG)
    assert longer.filter(pl.col("session") <= m_end).equals(cut)


def test_mark_panel_flags_own_month_trailing_window_and_forward_start() -> None:
    bars = _bars("A", [10.0] * 30 + [20.0] * 50)
    months = flagged_name_months(bars, NO_SPLITS, CFG)
    cfg = CFG.model_copy(update={"trailing_sessions": 5})
    p = bars.with_columns(
        pl.int_range(pl.len(), dtype=pl.UInt32).alias("rid"),
        pl.int_range(pl.len(), dtype=pl.Int32).alias("si"),
    )
    out = mark_panel(p, months, cfg)
    first = p.filter(pl.col("session").dt.truncate("1mo") == S[30].replace(day=1))["si"]
    ms, me = int(first.min()), int(first.max())  # type: ignore[arg-type]
    bad = set(out.filter(pl.col("jbad"))["si"].to_list())
    assert bad == set(range(ms, me + 5 + 1))
    # a row before the month sees it start ahead; one after it sees none
    assert out.filter(pl.col("si") == 0)["jms"].to_list() == [ms]
    assert out.filter(pl.col("si") == me + 1)["jms"].to_list() == [None]


def test_drop_windows_with_jump_removes_names_with_a_flagged_month_in_the_window() -> None:
    a = _bars("A", [10.0] * 30 + [20.0] * 30)
    b = _bars("B", [10.0] * 60)
    frame = pl.concat([a, b])
    months = flagged_name_months(frame, NO_SPLITS, CFG)
    kept, n = drop_windows_with_jump(frame, months, S[0])
    assert kept["security_id"].unique().to_list() == ["B"] and n == 1
    kept, n = drop_windows_with_jump(frame, months, S[59])  # window starts after the month
    assert kept.height == frame.height and n == 0


def _counts(sid: str, rows: list[tuple[date, float]]) -> pl.DataFrame:
    return pl.DataFrame(
        {"security_id": sid, "as_of_date": [d for d, _ in rows], "value": [v for _, v in rows]}
    )


def test_share_count_confirms_a_missing_split_and_drops_a_genuine_move() -> None:
    bars = _bars("A", [10.0] * 30 + [40.0] * 30)  # price x4 (a 1-for-4 reverse split, unstored)
    cfg = CFG
    moved = _counts("A", [(S[10], 4000.0), (S[40], 1000.0)])  # shares / 4: confirmed
    out = flagged_days(bars, NO_SPLITS, cfg, moved)
    assert out["basis"].to_list() == ["shares"]
    flat = _counts("A", [(S[10], 4000.0), (S[40], 4010.0)])  # count unchanged: a real move
    assert flagged_days(bars, NO_SPLITS, cfg, flat).is_empty()
    only_before = _counts("A", [(S[10], 4000.0)])  # nothing after: the bare rule stands
    assert flagged_days(bars, NO_SPLITS, cfg, only_before)["basis"].to_list() == ["no_shares"]
    assert flagged_days(bars, NO_SPLITS, cfg)["basis"].to_list() == ["no_shares"]
    off = cfg.model_copy(update={"confirm_with_shares": False})
    assert flagged_days(bars, NO_SPLITS, off, flat)["basis"].to_list() == ["bare"]


def test_share_confirmation_counts_the_splits_stored_between_the_two_counts() -> None:
    bars = _bars("A", [10.0] * 20 + [5.0] * 10 + [20.0] * 30)  # 2-for-1 on 20, x4 on 30
    other = _splits("A", S[20], 2.0)  # a stored 2-for-1 between the counts doubles the count
    counts = _counts("A", [(S[10], 4000.0), (S[40], 2000.0)])  # x2 split, /4 reverse: /2
    days = jump_days(bars, other, CFG)
    assert days["session"].to_list() == [S[30]]
    assert confirm_with_shares(days, counts, other, CFG)["basis"].to_list() == ["shares"]
