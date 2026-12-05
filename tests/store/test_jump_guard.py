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
HEADER = "security_id,month,bucket,reason\n"


def _list(*rows: tuple[str, str]) -> pl.DataFrame:
    return parse_exclusions(HEADER + "".join(f"{s},{m},a_missing_split,x\n" for s, m in rows))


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
    assert out.height == 229  # the #4119 audit's a_* and b_* name-months, all years
    assert set(out["bucket"].unique()) <= {
        "a_missing_split",
        "a_missing_split_broad",
        "b_split_applied_wrong",
        "b_split_misdated",
    }
    assert (out["month"].dt.day() == 1).all()
    assert not out.select("security_id", "month").is_duplicated().any()
    assert listed_months(CFG, through=date(2023, 12, 31)).height == 137  # 2016-2023


def test_a_listed_month_is_dropped_and_an_unlisted_150_percent_month_is_kept() -> None:
    month = S[30].replace(day=1)
    listed = _list(("A", month.isoformat()))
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
    out = mark_panel(p, _list(("A", month.isoformat())), JumpGuardConfig(trailing_sessions=5))
    ms = int(p.filter(pl.col("session").dt.truncate("1mo") == month)["si"].min())  # type: ignore[arg-type]
    me = int(p.filter(pl.col("session").dt.truncate("1mo") == month)["si"].max())  # type: ignore[arg-type]
    assert set(out.filter(pl.col("jbad"))["si"].to_list()) == set(range(ms, me + 5 + 1))


def test_a_read_as_of_a_date_never_sees_a_later_listed_month() -> None:
    """No look-ahead: the list is a data-quality exclusion, not a signal, and a read as of
    `through` uses only the months up to that month."""
    cfg = JumpGuardConfig()
    early = listed_months(cfg, through=date(2019, 3, 15))
    full = listed_months(cfg)
    assert early.filter(pl.col("month") > date(2019, 3, 1)).is_empty()
    assert full.filter(pl.col("month") > date(2019, 3, 1)).height > 0
    # a month listed for the read's own month counts (its rows are read)
    assert (
        early.sort("security_id", "month").rows()
        == full.filter(pl.col("month") <= date(2019, 3, 1)).sort("security_id", "month").rows()
    )


def test_disabled_guard_lists_nothing_and_identity_follows_the_list(tmp_path: Path) -> None:
    off = JumpGuardConfig(enabled=False)
    assert load_exclusions(off).is_empty()
    path = tmp_path / "list.csv"
    path.write_text(HEADER + "A,2019-03-01,a_missing_split,x\n", encoding="utf-8")
    custom = JumpGuardConfig(exclusions_path=str(path))
    assert load_exclusions(custom).height == 1
    assert identity(custom)["exclusions_sha256"] != identity(CFG)["exclusions_sha256"]


def test_a_malformed_list_is_refused() -> None:
    with pytest.raises(ValueError, match="columns"):
        parse_exclusions("a,b\n1,2\n")
    with pytest.raises(ValueError, match="first-of-month"):
        parse_exclusions(HEADER + "A,2019-03-05,a_missing_split,x\n")
    with pytest.raises(ValueError, match="twice"):
        parse_exclusions(
            HEADER + "A,2019-03-01,a_missing_split,x\nA,2019-03-01,b_split_misdated,x\n"
        )


def test_drop_windows_with_jump_removes_names_with_a_listed_month_in_the_window() -> None:
    frame = pl.concat([_panel("A", [10.0] * 60), _panel("B", [10.0] * 60)])
    months = _list(("A", S[30].replace(day=1).isoformat()))
    kept, n = drop_windows_with_jump(frame, months, S[0])
    assert kept["security_id"].unique().to_list() == ["B"] and n == 1
    kept, n = drop_windows_with_jump(frame, months, S[59])  # window starts after the month
    assert kept.height == frame.height and n == 0
