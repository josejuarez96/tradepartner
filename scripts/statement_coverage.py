"""Print statement-fact coverage by year for a store, read-only (#3792).

    uv run python scripts/statement_coverage.py STORE.duckdb [--events events.csv]

`events.csv` has `cik,date` columns (an event study's universe); without it the
cohort is every CIK with a fresh revenue fact at each year end.
"""

from __future__ import annotations

import argparse
import csv
from datetime import date
from pathlib import Path

import duckdb

from tradepartner.config import Settings
from tradepartner.store.statement_coverage import coverage_by_year, render

NAMES = (
    "revenue", "revenue_financial", "gross_profit", "operating_cash_flow", "total_assets",
    "operating_income", "cash", "capex", "long_term_debt", "long_term_debt_noncurrent",
    "debt_current", "short_term_borrowings", "net_income", "book_equity", "total_liabilities",
    "stock_issued", "debt_issued", "debt_repaid",
)  # fmt: skip


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("store", type=Path)
    parser.add_argument("--events", type=Path)
    parser.add_argument("--from-year", type=int, default=2016)
    parser.add_argument("--to-year", type=int, default=2023)
    args = parser.parse_args()
    events = None
    if args.events:
        with args.events.open() as handle:
            events = [(r["cik"], date.fromisoformat(r["date"])) for r in csv.DictReader(handle)]
    max_age = Settings().universe.max_shares_age_days
    conn = duckdb.connect(str(args.store), read_only=True)
    try:
        rows = coverage_by_year(
            conn,
            NAMES,
            range(args.from_year, args.to_year + 1),
            max_age_days=max_age,
            events=events,
        )
    finally:
        conn.close()
    print(render(rows, NAMES))


if __name__ == "__main__":
    main()
