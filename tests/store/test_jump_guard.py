"""The research exclusion list (#4169): a listed name-month is dropped, an unlisted one kept."""

from __future__ import annotations

from datetime import date
from pathlib import Path

import polars as pl
import pytest

from tradepartner.calendar import all_sessions
from tradepartner.config import JumpGuardConfig, Settings
from tradepartner.store.jump_guard import (
    drop_windows_with_jump,
    identity,
    listed_months,
    load_exclusions,
    mark_panel,
    parse_exclusions,
    present_months,
)

CFG = JumpGuardConfig()
S = [d for d in all_sessions() if d >= date(2019, 1, 2)][:80]
HEADER = "security_id,month,session,bucket,reason\n"


def _list(*rows: tuple[str, str]) -> pl.DataFrame:
    """Rows of `(security_id, jump session)`; the month is the session's."""
    return parse_exclusions(
        HEADER + "".join(f"{s},{d[:8]}01,{d},a_missing_split,x\n" for s, d in rows)
    )


def _panel(sid: str, closes: list[float]) -> pl.DataFrame:
    n = len(closes)
    return pl.DataFrame(
        {
            "rid": pl.Series(range(n), dtype=pl.UInt32),
            "security_id": sid,
            "session": S[:n],
            "si": pl.Series(range(n), dtype=pl.Int32),
            "close": closes,
        }
    )


def test_defaults_come_from_config() -> None:
    assert Settings().jump_guard == CFG
    assert CFG.enabled and CFG.exclusions_path == "" and CFG.trailing_sessions == 252


def test_the_packaged_list_loads_with_the_audit_buckets_only() -> None:
    out = load_exclusions(CFG)
    assert out.height == 228  # the #4119 audit's a_* and b_* name-months, all years
    assert set(out["bucket"].unique()) <= {
        "a_missing_split",
        "a_missing_split_broad",
        "b_split_applied_wrong",
        "b_split_misdated",
    }
    assert (out["month"].dt.day() == 1).all()
    assert not out.select("security_id", "month").is_duplicated().any()
    assert listed_months(CFG, through=date(2023, 12, 31)).height == 136  # 2016-2023


def test_a_listed_month_is_dropped_and_an_unlisted_150_percent_month_is_kept() -> None:
    month = S[30].replace(day=1)
    listed = _list(("A", S[30].isoformat()))
    # A (listed) and B (an unlisted genuine +150% move on the same day) alike
    a = _panel("A", [10.0] * 30 + [25.0] * 30)
    b = _panel("B", [10.0] * 30 + [25.0] * 30).with_columns(pl.col("rid") + 100)
    p = pl.concat([a, b])
    out = mark_panel(p, listed, JumpGuardConfig(trailing_sessions=5))
    bad = out.filter(pl.col("jbad"))
    assert bad["security_id"].unique().to_list() == ["A"]
    in_month = p.filter(
        (pl.col("security_id") == "A") & (pl.col("session").dt.truncate("1mo") == month)
    )
    assert set(in_month["rid"].to_list()) <= set(bad["rid"].to_list())
    assert out.filter(pl.col("security_id") == "B")["jbad"].not_().all()
    assert present_months(p, listed).height == 1


def test_trailing_window_after_a_listed_month_is_dropped_then_released() -> None:
    month = S[30].replace(day=1)
    p = _panel("A", [10.0] * 80)
    out = mark_panel(p, _list(("A", S[30].isoformat())), JumpGuardConfig(trailing_sessions=5))
    ms = int(p.filter(pl.col("session").dt.truncate("1mo") == month)["si"].min())  # type: ignore[arg-type]
    me = int(p.filter(pl.col("session").dt.truncate("1mo") == month)["si"].max())  # type: ignore[arg-type]
    assert set(out.filter(pl.col("jbad"))["si"].to_list()) == set(range(ms, me + 5 + 1))


def test_a_read_as_of_a_date_never_acts_on_a_later_jump_even_in_the_same_month() -> None:
    """No look-ahead: the list is a data-quality exclusion, not a signal, and a read as of
    `through` uses only the jumps on or before it, even one later in the same month."""
    cfg = JumpGuardConfig()
    full = load_exclusions(cfg)
    row = full.filter(pl.col("month") == pl.col("session").dt.truncate("1mo")).row(0, named=True)
    before = row["session"].replace(day=1)
    assert listed_months(cfg, [row["security_id"]], before).is_empty() or (before >= row["session"])
    assert listed_months(cfg, [row["security_id"]], row["session"]).height >= 1
    early = listed_months(cfg, through=date(2019, 3, 15))
    assert early.filter(pl.col("session") > date(2019, 3, 15)).is_empty()
    # a signal window read at t keeps a name whose listed jump is after t
    months = _list(("A", S[30].isoformat()))
    frame = _panel("A", [10.0] * 20)
    asof = listed_months_from(months, S[10])
    assert drop_windows_with_jump(frame, asof, S[0])[1] == 0
    assert drop_windows_with_jump(frame, listed_months_from(months, S[30]), S[0])[1] == 1


def listed_months_from(months: pl.DataFrame, through: date) -> pl.DataFrame:
    return months.filter(pl.col("session") <= through)


def test_an_outcome_window_holding_a_listed_jump_is_marked() -> None:
    p = _panel("A", [10.0] * 80)
    out = mark_panel(p, _list(("A", S[40].isoformat())), JumpGuardConfig(trailing_sessions=5))
    jsi = out.sort("si")["jsi"].to_list()
    assert jsi[:40] == [40] * 40  # every row before the jump sees it next
    assert jsi[40:] == [None] * 40
    h = 5  # an event h - 1 sessions before the jump has it inside its window; h + 1 does not
    row = out.filter(pl.col("si") == 40 - (h - 1)).row(0, named=True)
    assert row["jsi"] - row["si"] <= h
    row = out.filter(pl.col("si") == 40 - (h + 1)).row(0, named=True)
    assert row["jsi"] - row["si"] > h


def test_disabled_guard_lists_nothing_and_identity_follows_the_list(tmp_path: Path) -> None:
    off = JumpGuardConfig(enabled=False)
    assert load_exclusions(off).is_empty()
    path = tmp_path / "list.csv"
    path.write_text(HEADER + "A,2019-03-01,2019-03-04,a_missing_split,x\n", encoding="utf-8")
    custom = JumpGuardConfig(exclusions_path=str(path))
    assert load_exclusions(custom).height == 1
    assert identity(custom)["exclusions_sha256"] != identity(CFG)["exclusions_sha256"]


def test_a_malformed_list_is_refused() -> None:
    with pytest.raises(ValueError, match="first-of-month"):
        parse_exclusions(HEADER + "A,2019-03-05,2019-03-05,a_missing_split,x\n")
    with pytest.raises(ValueError, match="columns"):
        parse_exclusions("a,b\n1,2\n")
    with pytest.raises(ValueError, match="its month"):
        parse_exclusions(HEADER + "A,2019-03-01,2019-04-05,a_missing_split,x\n")
    with pytest.raises(ValueError, match="twice"):
        parse_exclusions(
            HEADER
            + "A,2019-03-01,2019-03-04,a_missing_split,x\n"
            + "A,2019-03-01,2019-03-05,b_split_misdated,x\n"
        )


def test_drop_windows_with_jump_removes_names_with_a_listed_month_in_the_window() -> None:
    frame = pl.concat([_panel("A", [10.0] * 60), _panel("B", [10.0] * 60)])
    months = _list(("A", S[30].isoformat()))
    kept, n = drop_windows_with_jump(frame, months, S[0])
    assert kept["security_id"].unique().to_list() == ["B"] and n == 1
    kept, n = drop_windows_with_jump(frame, months, S[59])  # window starts after the month
    assert kept.height == frame.height and n == 0
