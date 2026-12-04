"""Statement-fact coverage by year (#3792): a read-only report.

For each year end the cohort is every CIK with a revenue fact (`revenue` or
`revenue_financial`) **known at that year end** and fresh within `max_age_days`;
for each statement name, the share of the cohort holding a fresh row of that
name known at the same instant. Every read is `known_at <= as_of`, so a fact
accepted after the year end never counts (no look-ahead), and no name is
imputed from another. An optional `events` list of `(cik, date)` pairs replaces
the cohort with the CIKs on those dates (an event study's own universe, each
event read at its own date, counted in the year of the date). It writes nothing.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta

import duckdb

#: The cohort anchor: an issuer with one of these has an income statement on file.
COHORT_NAMES: tuple[str, ...] = ("revenue", "revenue_financial")

_SQL = """
SELECT DISTINCT cik FROM statement_facts
WHERE fact_name = ANY(?) AND known_at <= ? AND period_end <= ? AND period_end >= ?
"""


@dataclass(frozen=True)
class YearCoverage:
    """One year end: the cohort size and, per name, how many cohort CIKs hold it."""

    year: int
    cohort: int
    held: dict[str, int]

    def share(self, name: str) -> float:
        """Held over cohort, `0.0` for an empty cohort."""
        return self.held.get(name, 0) / self.cohort if self.cohort else 0.0


def _end_of_day(day: date) -> datetime:
    """The last instant of `day` in UTC: everything accepted on or before it."""
    return datetime.combine(day, time.max, tzinfo=UTC)


def _ciks(
    conn: duckdb.DuckDBPyConnection, names: Sequence[str], as_of: date, max_age_days: int
) -> set[str]:
    rows = conn.execute(
        _SQL, [list(names), _end_of_day(as_of), as_of, as_of - timedelta(days=max_age_days)]
    ).fetchall()
    return {str(r[0]) for r in rows}


def coverage_by_year(
    conn: duckdb.DuckDBPyConnection,
    names: Sequence[str],
    years: Iterable[int],
    *,
    max_age_days: int,
    events: Sequence[tuple[str, date]] | None = None,
) -> list[YearCoverage]:
    """Per year, the cohort and each name's holders, all read at that year end
    (or, with `events`, at each event's own date)."""
    out: list[YearCoverage] = []
    for year in years:
        if events is None:
            as_of = date(year, 12, 31)
            cohort = _ciks(conn, COHORT_NAMES, as_of, max_age_days)
            held = {n: len(cohort & _ciks(conn, [n], as_of, max_age_days)) for n in names}
            out.append(YearCoverage(year, len(cohort), held))
            continue
        in_year = [(c, d) for c, d in events if d.year == year]
        counts = dict.fromkeys(names, 0)
        cache: dict[tuple[str, date], set[str]] = {}
        for cik, day in in_year:
            for n in names:
                if (key := (n, day)) not in cache:
                    cache[key] = _ciks(conn, [n], day, max_age_days)
                counts[n] += cik in cache[key]
        out.append(YearCoverage(year, len(in_year), counts))
    return out


def render(rows: Sequence[YearCoverage], names: Sequence[str]) -> str:
    """The report as text: one line per name, one column per year."""
    lines = ["cohort  " + "  ".join(f"{r.year}={r.cohort}" for r in rows)]
    for name in names:
        cells = "  ".join(
            f"{r.year}={r.held.get(name, 0)}/{r.cohort} ({r.share(name):.0%})" for r in rows
        )
        lines.append(f"{name}: {cells}")
    return "\n".join(lines)
