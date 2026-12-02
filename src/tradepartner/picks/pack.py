"""Pure calculations for `picks pack`: trailing returns, distance from the 52-week high,
the latest fundamentals, recent corporate actions, the book's holdings and the summary text.
No I/O; the store is read at the edge (`pack_cmd.py`) through the as-of readers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta

from tradepartner.picks.rules import PickList

#: Trailing windows in calendar days. A base price more than `BASE_SLACK_DAYS` before the
#: target date (a stale series) gives no return.
WINDOWS: dict[str, int] = {"ret_1w": 7, "ret_1m": 30, "ret_3m": 91, "ret_12m": 365}
BASE_SLACK_DAYS = 5
HIGH_DAYS = 365
#: The statement facts the pack asks for; any the store lacks is reported, not invented.
FACTS: tuple[str, ...] = ("revenue", "net_income", "total_assets", "total_equity", "gross_profit")


def _on_or_before(series: Mapping[date, float], day: date) -> tuple[date, float] | None:
    days = [d for d in series if d <= day]
    return (max(days), series[max(days)]) if days else None


def trailing_returns(series: Mapping[date, float], as_of: date) -> dict[str, float | None]:
    """Return over each window from `series` (adjusted closes), none past `as_of`."""
    end = _on_or_before(series, as_of)
    out: dict[str, float | None] = dict.fromkeys(WINDOWS)
    if end is None:
        return out
    for name, days in WINDOWS.items():
        target = as_of - timedelta(days=days)
        base = _on_or_before(series, target)
        if base and (target - base[0]).days <= BASE_SLACK_DAYS and base[1] > 0:
            out[name] = end[1] / base[1] - 1
    return out


def distance_from_high(series: Mapping[date, float], as_of: date) -> float | None:
    """Last close over the highest close of the past year, minus one (0 at the high)."""
    start = as_of - timedelta(days=HIGH_DAYS)
    window = {d: v for d, v in series.items() if start <= d <= as_of}
    if not window:
        return None
    return window[max(window)] / max(window.values()) - 1


@dataclass(frozen=True)
class Fact:
    """One stored statement fact."""

    name: str
    value: float
    period_end: date
    period_days: int
    form: str
    known_at: datetime


def latest_facts(facts: Sequence[Fact], at: datetime) -> dict[str, Fact]:
    """Per fact name the latest period known at `at` (the longest period on a tie)."""
    best: dict[str, Fact] = {}
    for f in facts:
        if f.known_at > at:
            continue
        cur = best.get(f.name)
        if cur is None or (f.period_end, f.period_days) > (cur.period_end, cur.period_days):
            best[f.name] = f
    return best


def recent_actions(actions: Sequence[tuple[str, date, float]], as_of: date, days: int = 90) -> str:
    """`type amount@ex_date` of the splits and dividends with an ex-date in the past `days`
    (or already announced), newest first; empty when none."""
    keep = [a for a in actions if a[1] >= as_of - timedelta(days=days)]
    return "; ".join(f"{k} {v:g}@{d}" for k, d, v in sorted(keep, key=lambda a: a[1], reverse=True))


@dataclass(frozen=True)
class Form4Row:
    """One stored non-derivative Form 4 line."""

    filer: str
    code: str
    acquired_disposed: str
    shares: float
    price: float | None
    transaction_date: date


#: Open-market purchase and sale: the only Form 4 codes counted as insider buying or selling.
OPEN_MARKET = ("P", "S")


def insider_net(rows: Sequence[Form4Row], as_of: date) -> dict[str, float]:
    """Net open-market insider shares and dollars over the last 30 and 90 days (buys
    positive), and the distinct insiders trading in the last 90."""
    out: dict[str, float] = {}
    for days in (30, 90):
        cut = as_of - timedelta(days=days)
        use = [r for r in rows if r.code in OPEN_MARKET and cut < r.transaction_date <= as_of]
        sign = [(1 if r.acquired_disposed == "A" else -1, r) for r in use]
        out[f"insider_net_shares_{days}d"] = sum(k * r.shares for k, r in sign)
        out[f"insider_net_usd_{days}d"] = sum(k * r.shares * (r.price or 0.0) for k, r in sign)
        if days == 90:
            out["insiders_90d"] = float(len({r.filer for r in use}))
    return out


def recent_filings(rows: Sequence[tuple[datetime, str]], as_of: date, days: int) -> tuple[int, str]:
    """Count and the sorted distinct item codes of (known_at, items) rows in the last `days`."""
    cut = as_of - timedelta(days=days)
    use = [items for known, items in rows if cut < known.astimezone(UTC).date() <= as_of]
    codes = sorted({c for items in use for c in items.split(",") if c})
    return len(use), ",".join(codes)


@dataclass(frozen=True)
class Holding:
    """A name the book holds now, from the stored lists."""

    ticker: str
    entry_date: date
    entry_price: float
    last_price: float
    reason: str

    @property
    def ret(self) -> float:
        """Price return since entry (raw prices; a split in between is not adjusted here)."""
        return self.last_price / self.entry_price - 1


def holdings(
    lists: Sequence[PickList],
    entry_session: Mapping[date, date],
    opens: Mapping[str, Mapping[date, float]],
    closes: Mapping[str, Mapping[date, float]],
    as_of: date,
) -> list[Holding]:
    """The latest list's names that are entered by `as_of`: entry date is the first session
    of the unbroken run of lists holding the name, entry price its open then, last price the
    last close on or before `as_of`; the reason is the latest list's."""
    done = [x for x in lists if entry_session[x.list_date] <= as_of]
    if not done:
        return []
    out: list[Holding] = []
    for pick in done[-1].picks:
        since = done[-1].list_date
        for old in reversed(done[:-1]):
            if pick.ticker not in {p.ticker for p in old.picks}:
                break
            since = old.list_date
        entry = entry_session[since]
        price = opens.get(pick.ticker, {}).get(entry)
        last = _on_or_before(closes.get(pick.ticker, {}), as_of)
        if price and last:
            out.append(Holding(pick.ticker, entry, price, last[1], pick.reason))
    return out


def summary(
    *,
    as_of: date,
    n_universe: int,
    price_session: date | None,
    edgar_known_at: datetime | None,
    facts_known_at: datetime | None,
    coverage: Mapping[str, int],
    missing_facts: Sequence[str],
    held: Sequence[Holding],
    sources: Sequence[str] = (),
    tbill: str = "",
) -> str:
    """The markdown summary: data age per source, coverage, and the book's holdings."""
    edgar = edgar_known_at.astimezone(UTC).date().isoformat() if edgar_known_at else "none"
    stmts = facts_known_at.astimezone(UTC).date().isoformat() if facts_known_at else "none"
    lines = [
        f"# Pick pack as of {as_of}",
        "",
        "Built only from rows the store knew at the end of that day (no look-ahead).",
        "",
        "## Data age",
        f"- latest price session: {price_session}",
        f"- latest EDGAR filing-index `known_at`: {edgar}",
        f"- latest statement-fact `known_at`: {stmts}",
        "- fundamentals and filings are as old as the EDGAR rows above; the price columns are"
        " as new as the price session.",
        "",
        f"## Universe: {n_universe} eligible securities",
    ]
    lines += [f"- {k}: {v} of {n_universe}" for k, v in coverage.items()]
    if missing_facts:
        lines.append(f"- not in the store at all: {', '.join(missing_facts)}")
    lines += ["", "## Other sources (rows known at as_of)"]
    lines += [f"- {x}" for x in sources]
    lines += [f"- T-bill: {tbill or 'no rate stored'}"]
    lines += ["", "## Current pick-book holdings"]
    if held:
        lines += [
            "| ticker | entry date | entry price | last | return | reason |",
            "|---|---|---|---|---|---|",
        ]
        lines += [
            f"| {h.ticker} | {h.entry_date} | {h.entry_price:.2f} | {h.last_price:.2f} "
            f"| {h.ret:+.1%} | {h.reason} |"
            for h in held
        ]
    else:
        lines.append("none")
    return "\n".join(lines) + "\n"
