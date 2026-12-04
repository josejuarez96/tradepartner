"""Point-in-time discrete quarters, trailing twelve months and instants from
`statement_facts` as reported (#3914).

Companies report income-statement and cash-flow figures year to date: a 10-Q
for the second fiscal quarter carries six months, the third nine, the 10-K a
year. `derive_statement_facts` turns those into like-for-like periods, as of a
moment `at`, from only the facts known by then:

- a reported three-month figure is a quarter as it stands (Q1, and any
  quarter a filer reports on its own);
- a longer year-to-date figure minus the longest earlier figure with the same
  `period_start` (the same fiscal year) is the quarter between them: Q2 = H1 -
  Q1, Q3 = 9M - H1, Q4 = FY - 9M. The two must leave one quarter's span, else
  the quarter is null with a reason. A reported three-month figure wins over
  a subtraction ending on the same day;
- TTM is the sum of four quarters that abut by date (each one's start is the
  day after the previous one's end), otherwise null with a reason. Nothing is
  interpolated, and fiscal-year changes are handled by these dates, never by
  calendar quarters;
- an annual figure passes through as `annual`; an instant (balance-sheet
  value, `period_days` 0) as `instant`.

Every output's `known_at` is the latest `known_at` of the inputs it used, so a
value is never visible before all its inputs were. `statement_facts` keeps the
first-accepted vintage of each period (amendments never overwrite it), and
this module uses those values as stored. `period_days` follows the store's
convention, `period_end - period_start` in days.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Literal

#: Period-length classes in days (`period_end - period_start`): a 13- or
#: 14-week or calendar quarter, any year-to-date span longer than a quarter,
#: and a 52-, 53-week or calendar year. The quarter and year bounds are the
#: ones the explore conditions used before #3914.
QUARTER_DAYS: tuple[int, int] = (80, 100)
YTD_MIN_DAYS = 170
ANNUAL_DAYS: tuple[int, int] = (350, 380)

Basis = Literal["quarter", "ttm", "instant", "annual"]
_ONE_DAY = timedelta(days=1)


@dataclass(frozen=True)
class ReportedFact:
    """One stored `statement_facts` row (first-accepted vintage)."""

    name: str
    value: float
    period_start: date | None
    period_end: date
    period_days: int
    known_at: datetime


@dataclass(frozen=True)
class DerivedFact:
    """One derived figure. `value` is None only with a `reason`."""

    name: str
    value: float | None
    period_start: date | None
    period_end: date
    period_days: int | None
    basis: Basis
    known_at: datetime
    reason: str | None = None


def _quarter_like(days: int) -> bool:
    return QUARTER_DAYS[0] <= days <= QUARTER_DAYS[1]


def _subtracted(r: ReportedFact, earlier: Sequence[ReportedFact]) -> DerivedFact:
    """The quarter ending with year-to-date figure `r`, from the latest of `earlier`."""
    if not earlier:
        return DerivedFact(
            r.name,
            None,
            None,
            r.period_end,
            None,
            "quarter",
            r.known_at,
            f"no earlier figure of the fiscal year starting {r.period_start} "
            f"to subtract from the {r.period_days}-day figure",
        )
    prev = max(earlier, key=lambda f: (f.period_end, f.known_at))
    start = prev.period_end + _ONE_DAY
    days = (r.period_end - start).days
    ka = max(r.known_at, prev.known_at)
    if not _quarter_like(days):
        return DerivedFact(
            r.name,
            None,
            None,
            r.period_end,
            None,
            "quarter",
            ka,
            f"the latest earlier figure of the fiscal year ends {prev.period_end}, "
            f"leaving {days} days, not one quarter",
        )
    return DerivedFact(r.name, r.value - prev.value, start, r.period_end, days, "quarter", ka)


def _quarters(rows: Sequence[ReportedFact]) -> dict[date, DerivedFact]:
    """The discrete quarter per period end, from duration rows of one name."""
    by_start: dict[date, list[ReportedFact]] = defaultdict(list)
    for r in rows:
        if r.period_start is not None:
            by_start[r.period_start].append(r)
    direct: dict[date, DerivedFact] = {}
    for r in sorted(rows, key=lambda f: (f.period_end, f.known_at, f.period_days)):
        if _quarter_like(r.period_days) and r.period_end not in direct:
            direct[r.period_end] = DerivedFact(
                r.name, r.value, r.period_start, r.period_end, r.period_days, "quarter", r.known_at
            )
    derived: dict[date, DerivedFact] = {}
    for r in sorted(rows, key=lambda f: (f.period_end, f.period_days)):
        if r.period_start is None or not YTD_MIN_DAYS <= r.period_days <= ANNUAL_DAYS[1]:
            continue
        q = _subtracted(r, [f for f in by_start[r.period_start] if f.period_end < r.period_end])
        cur = derived.get(r.period_end)
        if cur is None or (cur.value is None and q.value is not None):
            derived[r.period_end] = q
    return derived | direct  # a reported three-month figure wins


def _ttm(q: DerivedFact, quarters: dict[date, DerivedFact]) -> DerivedFact:
    """The four abutting quarters ending with `q` summed, or null naming the first gap."""
    chain = [q]
    reason: str | None = None
    while True:
        cur = chain[-1]
        if cur.value is None or cur.period_start is None:
            reason = f"quarter ending {cur.period_end} is unknown: {cur.reason}"
            break
        if len(chain) == 4:
            break
        prev_end = cur.period_start - _ONE_DAY
        prev = quarters.get(prev_end)
        if prev is None:
            reason = f"no quarter ending {prev_end} (four abutting quarters needed)"
            break
        chain.append(prev)
    ka = max(c.known_at for c in chain)
    start = chain[-1].period_start
    if reason is not None or start is None:
        return DerivedFact(q.name, None, None, q.period_end, None, "ttm", ka, reason)
    total = sum(c.value for c in chain if c.value is not None)
    return DerivedFact(q.name, total, start, q.period_end, (q.period_end - start).days, "ttm", ka)


def derive_statement_facts(facts: Iterable[ReportedFact], at: datetime) -> list[DerivedFact]:
    """Quarters, TTM, annual and instant figures from the facts known by `at`.

    Facts with `known_at` after `at` are ignored; every output carries the
    latest `known_at` of its inputs. Sorted by name, basis and period end.
    `at` must be tz-aware.
    """
    if at.tzinfo is None:
        raise ValueError("at must be timezone-aware")
    by_name: dict[str, list[ReportedFact]] = defaultdict(list)
    for f in facts:
        if f.known_at <= at:
            by_name[f.name].append(f)
    out: list[DerivedFact] = []
    for name, rows in by_name.items():
        durations = [r for r in rows if r.period_days != 0]
        out.extend(
            DerivedFact(name, r.value, None, r.period_end, 0, "instant", r.known_at)
            for r in rows
            if r.period_days == 0
        )
        out.extend(
            DerivedFact(
                name, r.value, r.period_start, r.period_end, r.period_days, "annual", r.known_at
            )
            for r in durations
            if ANNUAL_DAYS[0] <= r.period_days <= ANNUAL_DAYS[1]
        )
        quarters = _quarters(durations)
        out.extend(quarters.values())
        out.extend(_ttm(q, quarters) for q in quarters.values())
    out.sort(key=lambda d: (d.name, d.basis, d.period_end, d.period_days or 0))
    return out


def latest_by_basis(derived: Iterable[DerivedFact]) -> dict[tuple[str, Basis], DerivedFact]:
    """Per `(name, basis)` the figure with the latest period end, null or not."""
    best: dict[tuple[str, Basis], DerivedFact] = {}
    for d in derived:
        cur = best.get((d.name, d.basis))
        if cur is None or d.period_end > cur.period_end:
            best[(d.name, d.basis)] = d
    return best
