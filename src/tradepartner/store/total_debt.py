"""Total debt, computed at read time (#3808; spec amendment 2026-12-03).

Total debt is the sum of two stored balances, `long_term_debt`
(`us-gaap:LongTermDebtNoncurrent`, else its noncurrent parent total
`us-gaap:LongTermDebtAndCapitalLeaseObligations`, #4122) and `long_term_debt_current`
(`us-gaap:LongTermDebtCurrent`), instants at one period end taken from **one
filing**. It is never read from the mixed `us-gaap:LongTermDebt` tag, which
carries current maturities for some filers and not others: a filing holding
only that tag, or only one of the two balances, yields no total (never a
guess, never a zero). The total is known when the later of its two rows is.
Nothing here writes.
"""

from __future__ import annotations

from datetime import datetime

import duckdb
import polars as pl

from tradepartner.store.asof import statement_facts_as_of

NONCURRENT = "long_term_debt"
CURRENT = "long_term_debt_current"

_COLUMNS = ("security_id", "period_end", "filing_accession", "total_debt", "known_at")


def total_debt(facts: pl.DataFrame) -> pl.DataFrame:
    """Total debt per `(security_id, period_end)` from a `statement_facts_as_of`
    frame: noncurrent plus current, instants of one filing accession only.

    Columns: `security_id`, `period_end`, `filing_accession`, `total_debt`,
    `known_at` (the later of the two rows'), sorted by `security_id`,
    `period_end`. A period holding one balance, or the two from different
    filings, has no row. Pure: it reads only the frame, so the as-of cut-off
    is the frame's own.
    """
    instants = facts.filter(
        (pl.col("period_days") == 0) & pl.col("fact_name").is_in([NONCURRENT, CURRENT])
    )
    keys = ["security_id", "period_end", "filing_accession"]
    noncurrent = instants.filter(pl.col("fact_name") == NONCURRENT).select(
        *keys, pl.col("value").alias("_noncurrent"), pl.col("known_at").alias("_k1")
    )
    current = instants.filter(pl.col("fact_name") == CURRENT).select(
        *keys, pl.col("value").alias("_current"), pl.col("known_at").alias("_k2")
    )
    joined = noncurrent.join(current, on=keys, how="inner")
    return (
        joined.select(
            *keys,
            (pl.col("_noncurrent") + pl.col("_current")).alias("total_debt"),
            pl.max_horizontal("_k1", "_k2").alias("known_at"),
        )
        .sort("security_id", "period_end")
        .select(*_COLUMNS)
    )


def total_debt_as_of(
    conn: duckdb.DuckDBPyConnection, t: datetime, security_ids: list[str] | None = None
) -> pl.DataFrame:
    """`total_debt` over `statement_facts_as_of(conn, t)`: only rows known by `t`."""
    return total_debt(statement_facts_as_of(conn, t, security_ids))
