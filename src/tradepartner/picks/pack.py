"""Pure calculations for `picks pack`: trailing returns, distance from the 52-week high,
the fundamentals' column layout, recent corporate actions, the book's holdings and the summary text.
No I/O; the store is read at the edge (`pack_cmd.py`) through the as-of readers."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import prod
from statistics import median

from tradepartner.calendar import previous_session
from tradepartner.picks.rules import PickList, effective_targets

#: Trailing windows in calendar days. A base price more than `BASE_SLACK_DAYS` before the
#: target date (a stale series) gives no return.
WINDOWS: dict[str, int] = {"ret_1w": 7, "ret_1m": 30, "ret_3m": 91, "ret_12m": 365}
BASE_SLACK_DAYS = 5
HIGH_DAYS = 365
#: The statement facts the pack asks for; any the store lacks is reported, not invented.
FACTS: tuple[str, ...] = ("revenue", "net_income", "total_assets", "total_equity", "gross_profit")
#: The bases each fact is printed on (#3914): flows as the latest discrete quarter, the
#: latest trailing twelve months and the latest reported year; balance-sheet values as
#: the latest instant. Each is its own column group `<fact>_<basis><suffix>`.
FACT_BASES: dict[str, tuple[str, ...]] = {
    n: ("instant",) if n in ("total_assets", "total_equity") else ("quarter", "ttm", "annual")
    for n in FACTS
}
FACT_SUFFIXES: tuple[str, ...] = ("", "_period_end", "_period_days", "_known_at", "_reason")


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
    officer_title: str | None = None


#: Open-market purchase and sale: the only Form 4 codes counted as insider buying or selling.
OPEN_MARKET = ("P", "S")


_CEO_TITLES = frozenset({"ceo", "chief executive officer"})
_CFO_TITLES = frozenset({"cfo", "chief financial officer"})
_TITLE_SPLIT = re.compile(r"\s*(?:&|/|;|,|\band\b)\s*")


def _title_is(title: str | None, wanted: frozenset[str]) -> bool:
    """Whether a filed officer title names the role, conservatively: periods dropped,
    case and spacing folded, then split on `&`, `/`, `;`, `,` and `and`; one whole part
    must equal a wanted name. "Former CEO", "Interim CEO", "Co-CEO" and "CEO of X" are
    not counted; an unknown (NULL) title is never a match."""
    if not title:
        return False
    parts = _TITLE_SPLIT.split(" ".join(title.replace(".", "").casefold().split()))
    return any(part in wanted for part in parts)


def insider_net(rows: Sequence[Form4Row], as_of: date) -> dict[str, float]:
    """Net open-market insider shares and dollars over the last 30 and 90 days (buys
    positive), and the distinct insiders trading in the last 90. `ceo_buys_90d` and
    `cfo_buys_90d` count distinct filers whose filed title names the role; filers who
    bought with no stored title are `untitled_buys_90d`, so a nonzero value means the
    CEO and CFO counts are lower bounds (a title is NULL until filed or backfilled)."""
    out: dict[str, float] = {}
    for days in (30, 90):
        cut = as_of - timedelta(days=days)
        use = [r for r in rows if r.code in OPEN_MARKET and cut < r.transaction_date <= as_of]
        sign = [(1 if r.acquired_disposed == "A" else -1, r) for r in use]
        out[f"insider_net_shares_{days}d"] = sum(k * r.shares for k, r in sign)
        out[f"insider_net_usd_{days}d"] = sum(k * r.shares * (r.price or 0.0) for k, r in sign)
        if days == 90:
            out["insiders_90d"] = float(len({r.filer for r in use}))
            buys = [r for r in use if r.acquired_disposed == "A"]
            out["ceo_buys_90d"] = float(
                len({r.filer for r in buys if _title_is(r.officer_title, _CEO_TITLES)})
            )
            out["cfo_buys_90d"] = float(
                len({r.filer for r in buys if _title_is(r.officer_title, _CFO_TITLES)})
            )
            out["untitled_buys_90d"] = float(len({r.filer for r in buys if not r.officer_title}))
    return out


def recent_filings(rows: Sequence[tuple[datetime, str]], as_of: date, days: int) -> tuple[int, str]:
    """Count and the sorted distinct item codes of (known_at, items) rows in the last `days`."""
    cut = as_of - timedelta(days=days)
    use = [items for known, items in rows if cut < known.astimezone(UTC).date() <= as_of]
    codes = sorted({c for items in use for c in items.split(",") if c})
    return len(use), ",".join(codes)


@dataclass(frozen=True)
class Holding:
    """A name the book holds now, from the stored lists. `short` is a short position."""

    ticker: str
    entry_date: date
    entry_price: float | None
    last_price: float | None
    reason: str
    short: bool = False
    #: the entry price is the raw recorded fill, not the adjusted open: no return is computed
    entry_from_fill: bool = False
    #: the book's recorded fills show it holds the name; False is only listed, not yet filled
    filled: bool = True

    @property
    def ret(self) -> float | None:
        """Return since entry on the basis the caller passes (adjusted, dividends in); a
        short earns the negative of the price move. None while either price is missing."""
        if self.entry_from_fill or not self.entry_price or self.last_price is None:
            return None
        move = self.last_price / self.entry_price - 1
        return -move if self.short else move


def holdings(
    lists: Sequence[PickList],
    entry_session: Mapping[date, date],
    opens: Mapping[str, Mapping[date, float]],
    closes: Mapping[str, Mapping[date, float]],
    as_of: date,
    max_hold: int | None = None,
    fill_cost: Mapping[str, float] | None = None,
    filled: Mapping[str, float] | None = None,
) -> list[Holding]:
    """The latest list's names that are entered by `as_of` and not past the holding limit:
    entry date is the first session of the unbroken run of lists holding the name on the same
    side, entry price its open then, last price the last close on or before `as_of`; the
    reason is the latest list's. A held name is never dropped for want of bars: a missing
    entry open falls back to `fill_cost` (the book's recorded average fill) and a price still
    missing stays None, which the summary prints as "price not yet available". `filled` maps
    each symbol the book's recorded fills show it holds to its signed shares (a fill on the
    other side than the pick's does not count): any other listed name is marked
    `filled=False` (listed, not yet filled), never presented as held; None means unknown and
    marks every name held (the callers without fill records)."""
    done = [x for x in lists if entry_session[x.list_date] <= as_of]
    if not done:
        return []
    held = effective_targets(done, max_hold)
    out: list[Holding] = []
    for pick in done[-1].picks:
        if pick.ticker not in held[-1]:
            continue
        since = done[-1].list_date
        for old, old_held in zip(reversed(done[:-1]), reversed(held[:-1]), strict=True):
            if (old_held.get(pick.ticker, pick.weight) < 0) != (pick.weight < 0) or (
                pick.ticker not in old_held
            ):
                break
            since = old.list_date
        entry = entry_session[since]
        price = opens.get(pick.ticker, {}).get(entry)
        last = _on_or_before(closes.get(pick.ticker, {}), as_of)
        from_fill = False
        if not price:
            price = (fill_cost or {}).get(pick.ticker)
            from_fill = price is not None
        out.append(
            Holding(
                pick.ticker, entry, price or None, last[1] if last else None,
                pick.reason, pick.weight < 0, from_fill,
                filled is None or ((filled.get(pick.ticker, 0.0) < 0) == (pick.weight < 0)
                and pick.ticker in filled),
            )
        )  # fmt: skip
    return out


def _back(day: date, sessions: int) -> date | None:
    """The trading session `sessions` before `day` (none outside the calendar)."""
    try:
        for _ in range(sessions):
            day = previous_session(day)
    except ValueError:
        return None
    return day


def session_return(series: Mapping[date, float], as_of: date, sessions: int) -> float | None:
    """Return over the last `sessions` trading sessions, which needs a value on `as_of`
    and on the session `sessions` before it (a stale or gappy series gives none, so a
    multi-session move is never passed off as a one-session one)."""
    base = _back(as_of, sessions)
    if base is None or as_of not in series or base not in series or series[base] <= 0:
        return None
    return series[as_of] / series[base] - 1


def volume_ratio(volumes: Mapping[date, float], as_of: date, window: int) -> float | None:
    """`as_of`'s volume over the median of the `window` trading sessions before it (none
    when `as_of` or any of those sessions has no bar, or the median is zero)."""
    prior: list[date] = []
    day = as_of
    try:
        for _ in range(window):
            day = previous_session(day)
            prior.append(day)
    except ValueError:
        return None
    if as_of not in volumes or any(d not in volumes for d in prior):
        return None
    base = median(volumes[d] for d in prior)
    return volumes[as_of] / base if base > 0 else None


def split_adjusted_volumes(
    volumes: Mapping[date, float], splits: Sequence[tuple[date, float]], as_of: date
) -> dict[date, float]:
    """`volumes` to `as_of`, with every session before a split's `ex_date <= as_of` multiplied
    by its ratio, so the last pre-split session of a 3:1 split reads 3x its printed shares
    and does not read as a spike against the sessions after it. A split dated `as_of` leaves
    that session's own bars alone: they are already printed on the new count."""
    ratios = sorted((ex_date, ratio) for ex_date, ratio in splits if ex_date <= as_of)
    return {
        d: v * prod(ratio for ex_date, ratio in ratios if ex_date > d)
        for d, v in volumes.items()
        if d <= as_of
    }


def movers(
    values: Mapping[str, float], n: int
) -> tuple[list[tuple[str, float]], list[tuple[str, float]]]:
    """The `n` largest gains and the `n` largest losses (ticker, return), best first."""
    ranked = sorted(values.items(), key=lambda kv: (-kv[1], kv[0]))
    gains = [kv for kv in ranked if kv[1] > 0][:n]
    losses = [kv for kv in reversed(ranked) if kv[1] < 0][:n]
    return gains, losses


def events_section(
    *,
    as_of: date,
    n_universe: int,
    moves: Mapping[str, tuple[list[tuple[str, float]], list[tuple[str, float]]]],
    spikes: Sequence[tuple[str, float]],
    spike_ratio: float,
    filings_8k: Mapping[str, str] | None,
    since: datetime,
    earnings: Mapping[str, str] | None,
    earnings_sessions: int,
) -> str:
    """The markdown event section for a fast book: the biggest moves and volume spikes of the
    eligible universe as of the latest session, 8-Ks accepted since the previous close, and
    names with a stored earnings-related filing in the last `earnings_sessions` sessions.
    `filings_8k` / `earnings` are ticker -> description, or None when the table holds no
    rows (said, not hidden). Volumes are the store's raw bar volume (IEX only)."""
    lines = ["", f"## Events as of {as_of} ({n_universe} eligible securities)", ""]
    for label, (gains, losses) in moves.items():
        lines += [
            f"### Largest {label} moves",
            "- up: " + (", ".join(f"{t} {r:+.1%}" for t, r in gains) or "none"),
            "- down: " + (", ".join(f"{t} {r:+.1%}" for t, r in losses) or "none"),
        ]
    lines += [
        "",
        f"### Volume spikes (volume over the prior-session median, at least {spike_ratio:g}x)",
        ", ".join(f"{t} {x:.1f}x" for t, x in spikes) or "none",
        "",
        f"### 8-K filings accepted after {since.astimezone(UTC):%Y-%m-%d %H:%M} UTC "
        "(the previous session's close)",
    ]
    if filings_8k is None:
        lines.append("the filing_events table holds no rows: not shown")
    else:
        lines += [f"- {t}: {d}" for t, d in sorted(filings_8k.items())] or ["none"]
    lines += ["", f"### Earnings-related filings in the last {earnings_sessions} sessions"]
    if earnings is None:
        lines.append("no filing rows stored: not shown")
    else:
        lines += [f"- {t}: {d}" for t, d in sorted(earnings.items())] or ["none"]
    lines += [
        "",
        "Not in the store: an earnings calendar, estimates or surprises. Earnings-related means a"
        " stored 8-K with an earnings item, or a 10-Q or 10-K, known in that window.",
    ]
    return "\n".join(lines) + "\n"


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
    book: str = "",
    events: str = "",
    screens: str = "",
    memory: str = "",
) -> str:
    """The markdown summary: data age per source, coverage, and the book's holdings."""
    edgar = edgar_known_at.astimezone(UTC).date().isoformat() if edgar_known_at else "none"
    stmts = facts_known_at.astimezone(UTC).date().isoformat() if facts_known_at else "none"
    lines = [
        f"# Pick pack as of {as_of}" + (f" (book {book})" if book else ""),
        "",
        "Built only from rows the store knew at the end of that day (no look-ahead).",
        "",
        "Statement figures are like for like, never a mix of period lengths. `<fact>_quarter`"
        " is the latest discrete fiscal quarter (a reported three-month figure, or a"
        " year-to-date figure less the earlier one of the same fiscal year: Q4 = year less"
        " nine months). `<fact>_ttm` is the sum of the latest four abutting quarters."
        " `<fact>_annual` is the latest reported fiscal year. `<fact>_instant` is the latest"
        " balance-sheet value. Each has `_period_end`, `_period_days` (end minus start: about"
        " 90 a quarter, about 364 a year, 0 an instant) and `_known_at` (the latest filing"
        " it uses). A blank figure with a `_reason` could not be derived from what was"
        " known; nothing is estimated. All blank: the store has no such figure.",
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
    lines += [events.rstrip("\n")] if events else []
    if screens:
        lines += ["", "## Recorded screens (the `candidates` column)", *screens.splitlines()]
    if memory:
        lines += ["", *memory.rstrip("\n").splitlines()]
    lines += ["", "## Current pick-book holdings"]
    unfilled = [h for h in held if not h.filled]
    held = [h for h in held if h.filled]
    if held:
        lines += [
            "| ticker | side | entry date | entry price | last | return | reason |",
            "|---|---|---|---|---|---|---|",
        ]
        na = "price not yet available"
        lines += [
            f"| {h.ticker} | {'short' if h.short else 'long'} | {h.entry_date} "
            f"| {na if h.entry_price is None else f'{h.entry_price:.2f}'} "
            f"| {na if h.last_price is None else f'{h.last_price:.2f}'} "
            f"| {na if h.ret is None else f'{h.ret:+.1%}'} | {h.reason} |"
            for h in held
        ]
    else:
        lines.append("none")
    if unfilled:
        lines += ["", "## Listed, not yet filled (not held: no recorded fill)"]
        lines += [f"- {h.ticker} ({'short' if h.short else 'long'}): {h.reason}" for h in unfilled]
    return "\n".join(lines) + "\n"
