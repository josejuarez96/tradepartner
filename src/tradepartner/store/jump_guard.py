"""The research jump guard (#4169): name-months with a fake price jump.

Pure functions over raw bars and stored splits; no store access. A day is a fake jump when
its split-adjusted close ratio reaches `1 + up_jump` / `1 + down_jump` (a clean 2:1 is
+100%) and either

* no split is stored for it and the raw close ratio is within `round_tolerance` of a round
  integer k or 1/k (a split the vendor never told us about), or
* a split is stored and the raw move still disagrees with it by `split_disagree_factor` or
  more (a wrong ratio or date).

No look-ahead: a day's flag reads only that bar, the one before it and the splits handed in,
so the caller passes the splits known at its as-of instant and the flag of a month never
depends on a bar after it (`tests/store/test_jump_guard.py`).
"""

from __future__ import annotations

from datetime import date, datetime

import duckdb
import polars as pl

from tradepartner.config import JumpGuardConfig
from tradepartner.store.asof import facts_as_of, live_actions_as_of

JUMP_COLUMNS = ("security_id", "session", "ratio", "split_ratio", "kind", "month")
MONTH_COLUMNS = ("security_id", "month")


def _empty_days() -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            "security_id": pl.Utf8,
            "session": pl.Date,
            "ratio": pl.Float64,
            "split_ratio": pl.Float64,
            "kind": pl.Utf8,
            "month": pl.Date,
        }
    )


def _near_round(ratio: pl.Expr, cfg: JumpGuardConfig) -> pl.Expr:
    """True where `ratio` is within the tolerance of an integer k >= 2 or of 1/k."""
    k_up = ratio.round(0)
    inv = (1.0 / ratio).round(0)
    up = (
        (k_up >= 2)
        & (k_up <= cfg.max_round_k)
        & ((ratio / k_up - 1.0).abs() <= cfg.round_tolerance)
    )
    down = (
        (inv >= 2) & (inv <= cfg.max_round_k) & ((ratio * inv - 1.0).abs() <= cfg.round_tolerance)
    )
    return up | down


def jump_days(bars: pl.DataFrame, splits: pl.DataFrame, cfg: JumpGuardConfig) -> pl.DataFrame:
    """The flagged days: `security_id`, `session`, `ratio` (raw close over the prior bar's),
    `split_ratio` (the product of the stored splits effective on the day, null if none),
    `kind` (`missing_split` or `split_mismatch`) and `month` (first day of the month).

    `bars` has `security_id`, `session`, `close` (raw, one row per bar); `splits` has
    `security_id`, `ex_date`, `ratio_or_amount` (shares out per share in; 2.0 is a 2-for-1).
    A split with no bar on its ex-date belongs to the first bar on or after it.
    """
    if bars.is_empty():
        return _empty_days()
    b = (
        bars.select("security_id", "session", pl.col("close").cast(pl.Float64))
        .sort("security_id", "session")
        .with_columns(
            (pl.col("close") / pl.col("close").shift(1).over("security_id")).alias("ratio")
        )
    )
    if splits.is_empty():
        per_day = pl.DataFrame(
            schema={"security_id": pl.Utf8, "session": pl.Date, "split_ratio": pl.Float64}
        )
    else:
        keys = b.select("security_id", "session").with_columns(pl.col("session").alias("_bar"))
        per_day = (
            splits.select("security_id", pl.col("ex_date").cast(pl.Date), "ratio_or_amount")
            .sort("ex_date")
            .join_asof(
                keys.sort("session"),
                left_on="ex_date",
                right_on="session",
                by="security_id",
                strategy="forward",
                check_sortedness=False,
            )
            .drop_nulls("_bar")
            .group_by("security_id", pl.col("_bar").alias("session"))
            .agg(pl.col("ratio_or_amount").cast(pl.Float64).product().alias("split_ratio"))
        )
    d = b.join(per_day, on=["security_id", "session"], how="left").drop_nulls("ratio")
    has = pl.col("split_ratio").is_not_null()
    adjusted = pl.col("ratio") * pl.coalesce(pl.col("split_ratio"), pl.lit(1.0))
    breach = (adjusted >= 1.0 + cfg.up_jump) | (adjusted <= 1.0 + cfg.down_jump)
    missing = breach & ~has & _near_round(pl.col("ratio"), cfg)
    mismatch = (
        breach
        & has
        & ((adjusted >= cfg.split_disagree_factor) | (adjusted <= 1.0 / cfg.split_disagree_factor))
    )
    out = (
        d.with_columns(
            pl.when(missing)
            .then(pl.lit("missing_split"))
            .when(mismatch)
            .then(pl.lit("split_mismatch"))
            .alias("kind"),
            pl.col("session").dt.truncate("1mo").alias("month"),
        )
        .drop_nulls("kind")
        .select(*JUMP_COLUMNS)
    )
    return out


def confirm_with_shares(
    days: pl.DataFrame,
    shares: pl.DataFrame,
    splits: pl.DataFrame,
    cfg: JumpGuardConfig,
) -> pl.DataFrame:
    """`days` with a `basis` column, the unconfirmed `missing_split` days left out.

    `shares` has `security_id`, `as_of_date`, `value` (the stored shares-outstanding counts,
    as filed). A `missing_split` day with a count dated before it and one dated on or after
    it is confirmed (`shares`) when the count moved by the price ratio's inverse, times the
    stored splits between the two dates, within `share_confirm_tolerance`, else dropped (a
    price move that left the share count alone). With no count on both sides it stays on
    the bare rule (`no_shares`). A `split_mismatch` day is not tested (`mismatch`). With
    `confirm_with_shares` off every day stays (`bare`).
    """
    if not cfg.confirm_with_shares:
        return days.with_columns(pl.lit("bare").alias("basis"))
    counts: dict[str, list[tuple[date, float]]] = {}
    for sid, as_of, value in shares.sort("as_of_date").iter_rows():
        if value is not None and value > 0:
            counts.setdefault(sid, []).append((as_of, float(value)))
    stored: dict[str, list[tuple[date, float]]] = {}
    for sid, ex, ratio in splits.select("security_id", "ex_date", "ratio_or_amount").iter_rows():
        stored.setdefault(sid, []).append((ex, float(ratio)))
    keep: list[str] = []
    for sid, day, ratio, kind in days.select("security_id", "session", "ratio", "kind").iter_rows():
        if kind != "missing_split":
            keep.append("mismatch")
            continue
        rows = counts.get(sid, [])
        before = [r for r in rows if r[0] < day]
        after = [r for r in rows if r[0] >= day]
        if not before or not after:
            keep.append("no_shares")
            continue
        (d0, v0), (d1, v1) = before[-1], after[0]
        expected = 1.0 / ratio
        for ex, r in stored.get(sid, []):
            if d0 < ex <= d1:
                expected *= r
        ok = abs((v1 / v0) / expected - 1.0) <= cfg.share_confirm_tolerance
        keep.append("shares" if ok else "")
    return days.with_columns(pl.Series("basis", keep, dtype=pl.Utf8)).filter(pl.col("basis") != "")


def jump_name_months(days: pl.DataFrame) -> pl.DataFrame:
    """The distinct `(security_id, month)` the flagged `days` fall in."""
    return days.select(*MONTH_COLUMNS).unique().sort(*MONTH_COLUMNS)


def flagged_days(
    bars: pl.DataFrame,
    splits: pl.DataFrame,
    cfg: JumpGuardConfig,
    shares: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """The flagged days after the share-count confirmation, with their `basis`
    (`shares`, `no_shares`, `mismatch` or `bare`); `shares=None` reads no counts, so
    every missing-split day rests on the bare rule. Empty when the guard is off."""
    if not cfg.enabled:
        return _empty_days().with_columns(pl.lit(None, dtype=pl.Utf8).alias("basis"))
    days = jump_days(bars, splits, cfg)
    if shares is None:
        return days.with_columns(pl.lit("no_shares").alias("basis"))
    return confirm_with_shares(days, shares, splits, cfg)


def flagged_name_months(
    bars: pl.DataFrame,
    splits: pl.DataFrame,
    cfg: JumpGuardConfig,
    shares: pl.DataFrame | None = None,
) -> pl.DataFrame:
    """The distinct flagged `(security_id, month)`; empty when the guard is off."""
    return jump_name_months(flagged_days(bars, splits, cfg, shares))


def candidate_ids(bars: pl.DataFrame, splits: pl.DataFrame, cfg: JumpGuardConfig) -> list[str]:
    """The securities with a `missing_split` candidate: the only ones whose share counts the
    confirmation reads."""
    if not cfg.enabled:
        return []
    days = jump_days(bars, splits, cfg).filter(pl.col("kind") == "missing_split")
    return sorted(days["security_id"].unique().to_list())


def drop_windows_with_jump(
    frame: pl.DataFrame, months: pl.DataFrame, window_start: object
) -> tuple[pl.DataFrame, int]:
    """`frame` (`security_id`, `session`, ...) without every security that has a flagged
    name-month from the month of `window_start` on (a trailing window containing it), and
    the number of flagged name-months behind that. The signal windows read here are one
    span per name, so the whole name leaves the read and its signal reports no history."""
    if months.is_empty() or frame.is_empty():
        return frame, 0
    first = pl.Series([window_start], dtype=pl.Date).dt.truncate("1mo")[0]
    hit = months.filter(
        (pl.col("month") >= first)
        & pl.col("security_id").is_in(frame["security_id"].unique().to_list())
    )
    if hit.is_empty():
        return frame, 0
    return frame.filter(~pl.col("security_id").is_in(hit["security_id"].to_list())), hit.height


def mark_panel(p: pl.DataFrame, months: pl.DataFrame, cfg: JumpGuardConfig) -> pl.DataFrame:
    """`p` (`rid`, `security_id`, `si`, `session`) with two columns for the explore reads.

    `jbad`: the row sits in a flagged name-month or within `trailing_sessions` after one, so
    its own month or a trailing feature window holds the fake jump. `jms`: the session index
    where the next flagged name-month after the row starts (null if none); an outcome window
    of h sessions contains it when `jms - si <= h`. Both are null/False with nothing flagged.
    """
    base = p.with_columns(pl.lit(False).alias("jbad"), pl.lit(None, dtype=pl.Int64).alias("jms"))
    if months.is_empty() or p.is_empty():
        return base
    span = (
        p.with_columns(pl.col("session").dt.truncate("1mo").alias("month"))
        .join(months, on=["security_id", "month"])
        .group_by("security_id", "month")
        .agg(
            pl.col("si").min().cast(pl.Int64).alias("ms"),
            pl.col("si").max().cast(pl.Int64).alias("me"),
        )
    )
    if span.is_empty():
        return base
    pair = p.select("rid", "security_id", pl.col("si").cast(pl.Int64)).join(
        span.select("security_id", "ms", "me"), on="security_id"
    )
    bad = (
        pair.filter(
            (pl.col("si") >= pl.col("ms")) & (pl.col("si") <= pl.col("me") + cfg.trailing_sessions)
        )
        .select("rid")
        .unique()
        .with_columns(pl.lit(True).alias("_bad"))
    )
    nxt = (
        pair.filter(pl.col("me") > pl.col("si"))
        .group_by("rid")
        .agg(pl.col("ms").min().alias("_jms"))
    )
    return (
        p.join(bad, on="rid", how="left")
        .join(nxt, on="rid", how="left")
        .with_columns(pl.col("_bad").fill_null(False).alias("jbad"), pl.col("_jms").alias("jms"))
        .drop("_bad", "_jms")
    )


SHARES_FACT = "shares_outstanding"


def flagged_days_as_of(
    conn: duckdb.DuckDBPyConnection,
    t: datetime,
    bars: pl.DataFrame,
    cfg: JumpGuardConfig,
    security_ids: list[str] | None = None,
) -> pl.DataFrame:
    """`flagged_days` for raw `bars` (`security_id`, `session`, `close`), reading the stored
    splits and, for the securities with a missing-split candidate, the shares-outstanding
    counts, each as known at `t`."""
    if not cfg.enabled:
        return flagged_days(bars, _no_splits(), cfg)
    splits = (
        live_actions_as_of(conn, t, security_ids)
        .filter(pl.col("action_type") == "split")
        .select("security_id", "ex_date", "ratio_or_amount")
    )
    if not cfg.confirm_with_shares:
        return flagged_days(bars, splits, cfg)
    ids = candidate_ids(bars, splits, cfg)
    shares = (
        facts_as_of(conn, t, ids)
        .filter(pl.col("fact_name") == SHARES_FACT)
        .sort("security_id", "as_of_date", "class_member", nulls_last=False)
        .group_by("security_id", "as_of_date", maintain_order=True)
        .agg(
            # the undimensioned total when the date has one, else the largest class row
            pl.col("value")
            .filter(pl.col("class_member").is_null())
            .first()
            .fill_null(pl.col("value").max())
            .alias("value")
        )
        if ids
        else pl.DataFrame(
            schema={"security_id": pl.Utf8, "as_of_date": pl.Date, "value": pl.Float64}
        )
    )
    return flagged_days(bars, splits, cfg, shares.select("security_id", "as_of_date", "value"))


def _no_splits() -> pl.DataFrame:
    return pl.DataFrame(
        schema={"security_id": pl.Utf8, "ex_date": pl.Date, "ratio_or_amount": pl.Float64}
    )
