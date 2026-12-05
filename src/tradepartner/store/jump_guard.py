"""The research exclusion list (#4169): name-months the #4119 audit marked suspect.

About 145 missing and 75 wrong stored splits make fake +100% / -60% days. They touch 0.034% of
name-months but land in the extreme deciles, which a winsorize fixes for means and not for
ranks. A price-ratio heuristic cannot tell them from genuine big moves (it dropped 241 real
moves to catch 71 of 137 bad splits on the clone), so research excludes exactly the
name-months the audit listed, `research_exclusions.csv`: `security_id`, `month` (first day),
`session` (the day of the bad price jump), `bucket` (the audit's `a_*` and `b_*` classes)
and a `reason`. Ids, dates and bucket names only; no vendor figures.

The list is a data-quality exclusion, not a signal: a listed month's prices are wrong
whatever the market did, and nothing about a name's later return chose it. It is applied
uniformly to every research read (explore runs and frames, backtest signal reads), never to
paper planning. A read as of `t` uses only the listed months up to `t`'s month, and the
exclusion of a month and of the trailing windows that contain it moves no row of another
month. Dropping a name-month removes its rows and the `trailing_sessions` sessions after it
(the trailing features that would read the bad prices); the number of name-months dropped is
logged per run.
"""

from __future__ import annotations

import csv
import io
from datetime import date
from importlib import resources
from pathlib import Path

import polars as pl

from tradepartner.config import JumpGuardConfig

_FILE = "research_exclusions.csv"
COLUMNS = ("security_id", "month", "session", "bucket", "reason")
MONTH_COLUMNS = ("security_id", "month")


def _empty() -> pl.DataFrame:
    return pl.DataFrame(
        schema={
            "security_id": pl.Utf8,
            "month": pl.Date,
            "session": pl.Date,
            "bucket": pl.Utf8,
            "reason": pl.Utf8,
        }
    )


def parse_exclusions(text: str) -> pl.DataFrame:
    """The list in `text` (CSV with `COLUMNS`). Raises `ValueError` on a wrong header, a
    month that is not a first-of-month date, or a repeated name-month."""
    reader = csv.DictReader(io.StringIO(text))
    if tuple(reader.fieldnames or ()) != COLUMNS:
        raise ValueError(f"research exclusions need the columns {COLUMNS}, got {reader.fieldnames}")
    rows = list(reader)
    if not rows:
        return _empty()
    out = pl.DataFrame(rows).with_columns(
        pl.col("month").str.to_date("%Y-%m-%d"), pl.col("session").str.to_date("%Y-%m-%d")
    )
    if (out["month"].dt.day() != 1).any():
        raise ValueError("research exclusions: every month must be a first-of-month date")
    if (out["session"].dt.truncate("1mo") != out["month"]).any():
        raise ValueError("research exclusions: every session must fall in its month")
    if out.select(MONTH_COLUMNS).is_duplicated().any():
        raise ValueError("research exclusions: a name-month is listed twice")
    return out.select(*COLUMNS)


def load_exclusions(cfg: JumpGuardConfig) -> pl.DataFrame:
    """The configured list: `cfg.exclusions_path`, else the packaged file. Empty when the
    guard is off."""
    if not cfg.enabled:
        return _empty()
    if cfg.exclusions_path:
        text = Path(cfg.exclusions_path).read_text(encoding="utf-8")
    else:
        text = resources.files("tradepartner.store").joinpath(_FILE).read_text(encoding="utf-8")
    return parse_exclusions(text)


def listed_months(
    cfg: JumpGuardConfig, security_ids: list[str] | None = None, through: date | None = None
) -> pl.DataFrame:
    """`security_id`, `month`, `session` (the jump day) of the listed name-months, kept to
    `security_ids` and to the jumps on or before `through`: a read as of a date never acts
    on a jump after it, even one later in the same month (no look-ahead)."""
    months = load_exclusions(cfg).select("security_id", "month", "session")
    if security_ids is not None:
        months = months.filter(pl.col("security_id").is_in(security_ids))
    if through is not None:
        months = months.filter(pl.col("session") <= through)
    return months


def present_months(p: pl.DataFrame, months: pl.DataFrame) -> pl.DataFrame:
    """The listed name-months that have rows in `p` (`security_id`, `session`): what a run
    actually drops, and the count it logs."""
    if months.is_empty() or p.is_empty():
        return months.clear()
    seen = p.select("security_id", pl.col("session").dt.truncate("1mo").alias("month")).unique()
    return months.join(seen, on=list(MONTH_COLUMNS))


def drop_windows_with_jump(
    frame: pl.DataFrame, months: pl.DataFrame, window_start: date
) -> tuple[pl.DataFrame, int]:
    """`frame` (`security_id`, `session`, ...) without every security that has a listed
    jump on or after `window_start` (a trailing window containing it), and
    the number of listed name-months behind that. The signal windows read here are one
    span per name, so the whole name leaves the read and its signal reports no history."""
    if months.is_empty() or frame.is_empty():
        return frame, 0
    ids = frame["security_id"].unique().to_list()
    hit = months.filter((pl.col("session") >= window_start) & pl.col("security_id").is_in(ids))
    if hit.is_empty():
        return frame, 0
    return frame.filter(~pl.col("security_id").is_in(hit["security_id"].to_list())), hit.height


def mark_panel(p: pl.DataFrame, months: pl.DataFrame, cfg: JumpGuardConfig) -> pl.DataFrame:
    """`p` (`rid`, `security_id`, `si`, `session`) with two columns.

    `jbad`: the row sits in a listed name-month or within `trailing_sessions` after one, so
    its own month or a trailing feature window holds the bad prices. `jsi`: the session index
    of the next listed jump strictly after the row (null if none); an outcome window of h
    sessions holds a bad price when `jsi - si <= h`. Both are False/null with nothing listed.
    """
    base = p.with_columns(pl.lit(False).alias("jbad"), pl.lit(None, dtype=pl.Int64).alias("jsi"))
    hit = present_months(p, months)
    if hit.is_empty():
        return base
    span = (
        p.with_columns(pl.col("session").dt.truncate("1mo").alias("month"))
        .join(hit.select(*MONTH_COLUMNS), on=list(MONTH_COLUMNS))
        .group_by("security_id", "month")
        .agg(
            pl.col("si").min().cast(pl.Int64).alias("ms"),
            pl.col("si").max().cast(pl.Int64).alias("me"),
        )
    )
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
    # the session index of each jump: its own bar, else the first bar after it
    bars = p.select("security_id", "session", pl.col("si").cast(pl.Int64).alias("_jsi")).sort(
        "session"
    )
    jumps = (
        hit.select("security_id", pl.col("session").alias("_day"))
        .sort("_day")
        .join_asof(
            bars,
            left_on="_day",
            right_on="session",
            by="security_id",
            strategy="forward",
            check_sortedness=False,
        )
        .drop_nulls("_jsi")
        .select("security_id", pl.col("_jsi").alias("jsi_next"))
        .sort("jsi_next")
    )
    nxt = (
        p.select("rid", "security_id", (pl.col("si").cast(pl.Int64) + 1).alias("_si1"))
        .sort("_si1")
        .join_asof(
            jumps,
            left_on="_si1",
            right_on="jsi_next",
            by="security_id",
            strategy="forward",
            check_sortedness=False,
        )
        .select("rid", pl.col("jsi_next").alias("_jsi"))
    )
    return (
        p.join(bad, on="rid", how="left")
        .join(nxt, on="rid", how="left")
        .with_columns(pl.col("_bad").fill_null(False).alias("jbad"), pl.col("_jsi").alias("jsi"))
        .drop("_bad", "_jsi")
    )


def identity(cfg: JumpGuardConfig) -> dict[str, object]:
    """What the guard changes in a look or frame: the switch, the trailing span and the
    sha256 of the list's rows, so a changed list is another look."""
    import hashlib

    rows = load_exclusions(cfg).sort(*MONTH_COLUMNS).select(*MONTH_COLUMNS, "session", "bucket")
    digest = hashlib.sha256(repr(rows.rows()).encode()).hexdigest()
    return {
        "enabled": cfg.enabled,
        "trailing_sessions": cfg.trailing_sessions,
        "exclusions_sha256": digest,
    }
