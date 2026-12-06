"""Flags stored statement values a filer tagged in the wrong scale (#4124).

Some filers report a figure in thousands as if it were units (or the reverse), so a
value is about 1,000x off the same company's neighbouring filings of the same field.
`scale_flagged` marks those rows; nothing is rewritten, the stored history keeps them,
and `drop_scale_flagged` (what research reads through) leaves them out and logs a count
per field.

Point in time: a row is judged against the two latest earlier-period figures of the
same security, field and period-length class that were already known at the row's own
`known_at`, and only when those two agree within `recover_factor` (a stable baseline).
The next figure (among the rows given) must also be back at the prior scale, so a genuine
rescale that persists is kept. Without that evidence nothing is flagged: a correct figure
after a bad one is kept, and so is the newest figure of a field, which is never flagged
because its check needs a next figure.
A flag uses only rows the caller passes (`statement_facts_as_of` cuts them at its `t`), so
a verdict at `t` rests on filings known by `t`. It is not fixed: a late-filed earlier-period
figure can become a row's neighbour and leave that row unflagged, so a flag can disappear at
a later cut.
"""

from __future__ import annotations

import logging

import polars as pl

from tradepartner.config_edgar import EdgarConfig

_LOG = logging.getLogger(__name__)

_GROUP = ["security_id", "fact_name", "_cls"]


def _near_scale(ratio: pl.Expr, factor: float, tol: float) -> pl.Expr:
    """True when `ratio` (positive) is within `tol` of `factor` or `1/factor`."""
    return ((ratio / factor - 1).abs() <= tol) | ((ratio * factor - 1).abs() <= tol)


def scale_flagged(facts: pl.DataFrame, cfg: EdgarConfig | None = None) -> pl.Series:
    """Boolean per row of `facts`: a value ~`statement_scale_factor`x off its prior figure.

    Needs `security_id`, `fact_name`, `period_days`, `period_end`, `known_at`, `value`.
    """
    cfg = cfg or EdgarConfig()
    if facts.is_empty():
        return pl.Series("flagged", [], dtype=pl.Boolean)
    cls = (
        pl.when(pl.col("period_days") == 0)
        .then(0)
        .when(pl.col("period_days") < 170)
        .then(1)
        .when(pl.col("period_days") < 350)
        .then(2)
        .otherwise(3)
        .alias("_cls")
    )
    idx = "_row"
    df = facts.select("security_id", "fact_name", "period_end", "known_at", "value", "period_days")
    df = df.with_row_index(idx).with_columns(cls).sort([*_GROUP, "period_end", "known_at"])
    shifted = []
    for n in (1, 2):
        # a neighbour counts only if it was known by this row's own known_at
        known_ok = pl.col("known_at").shift(n).over(_GROUP) <= pl.col("known_at")
        shifted.append(
            pl.when(known_ok)
            .then(pl.col("value").shift(n).over(_GROUP).abs())
            .otherwise(None)
            .alias(f"_p{n}")
        )
    # the next figure of the same field, from the rows given (the caller cut them at its
    # `t`, so only filings known by `t`); a row with none yet is not flagged
    shifted.append(pl.col("value").shift(-1).over(_GROUP).abs().alias("_n1"))
    df = df.with_columns(shifted)
    v = pl.col("value").abs()
    p1, p2 = pl.col("_p1"), pl.col("_p2")
    tol, fac = cfg.statement_scale_tolerance, cfg.statement_scale_factor
    off = (v > 0) & (p1 > 0) & _near_scale(v / p1, fac, tol)
    rec = cfg.statement_scale_recover_factor
    stable = (p1 > 0) & (p2 > 0) & (p1 / p2 <= rec) & (p2 / p1 <= rec)  # two agreeing priors
    n1 = pl.col("_n1")
    returns = (
        (n1 > 0) & (p1 > 0) & (n1 / p1 <= rec) & (p1 / n1 <= rec)
    )  # next is back at the prior scale
    df = df.with_columns(
        (off & stable.fill_null(False) & returns.fill_null(False)).fill_null(False).alias("_f")
    )
    return df.sort(idx)["_f"].alias("flagged")


def drop_scale_flagged(facts: pl.DataFrame, cfg: EdgarConfig | None = None) -> pl.DataFrame:
    """`facts` without the scale-flagged rows; logs one line with the counts per field."""
    cfg = cfg or EdgarConfig()
    if not cfg.statement_scale_guard_enabled or facts.is_empty():
        return facts
    flag = scale_flagged(facts, cfg)
    n = int(flag.sum())
    if n == 0:
        return facts
    per = facts.filter(flag).group_by("fact_name").len().sort("fact_name")
    _LOG.warning(
        "statement scale guard: %d of %d facts skipped (~%gx off the prior figure): %s",
        n,
        facts.height,
        cfg.statement_scale_factor,
        ", ".join(f"{a}={b}" for a, b in per.iter_rows()),
    )
    return facts.filter(~flag)
