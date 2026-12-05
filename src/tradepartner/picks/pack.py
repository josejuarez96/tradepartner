"""Pure calculations for `picks pack`: trailing returns, distance from the 52-week high,
the fundamentals' column layout, recent corporate actions, the book's holdings and the summary text.
No I/O; the store is read at the edge (`pack_cmd.py`) through the as-of readers."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from math import prod
from statistics import median

from pydantic import Field
from pydantic_settings import BaseSettings, SettingsConfigDict

from tradepartner.calendar import previous_session
from tradepartner.picks.rules import PickList, effective_targets
from tradepartner.store.statement_derivation import DerivedFact

#: Trailing windows in calendar days. A base price more than `BASE_SLACK_DAYS` before the
#: target date (a stale series) gives no return.
WINDOWS: dict[str, int] = {"ret_1w": 7, "ret_1m": 30, "ret_3m": 91, "ret_12m": 365}
BASE_SLACK_DAYS = 5
HIGH_DAYS = 365
#: The statement facts the pack asks for; any the store lacks is reported, not invented.
FACTS: tuple[str, ...] = (
    "revenue", "net_income", "total_assets", "book_equity", "gross_profit",
    "operating_cash_flow", "operating_income", "eps_diluted", "cash", "long_term_debt",
)  # fmt: skip
#: Balance-sheet facts (an instant). EPS keeps only the reported year: a sum or difference of
#: per-share figures over changing share counts is not an EPS.
INSTANT_FACTS = ("total_assets", "book_equity", "cash", "long_term_debt")
#: The bases each fact is printed on (#3914): flows as the latest discrete quarter, the
#: latest trailing twelve months and the latest reported year; balance-sheet values as
#: the latest instant. Each is its own column group `<fact>_<basis><suffix>`.
FACT_BASES: dict[str, tuple[str, ...]] = {
    n: ("instant",)
    if n in INSTANT_FACTS
    else ("annual",)
    if n == "eps_diluted"
    else ("quarter", "ttm", "annual")
    for n in FACTS
}
FACT_SUFFIXES: tuple[str, ...] = ("", "_period_end", "_period_days", "_known_at", "_reason")


class PackConfig(BaseSettings):
    """The pack's own thresholds, from `PICKS_PACK_*` env vars (#3970): the sorted screen's
    size, the insider windows, the age past which a source is called stale, and the
    exhaustion flag's two cut-offs. Nothing here is a literal in the calculations."""

    model_config = SettingsConfigDict(env_prefix="PICKS_PACK_", extra="ignore")

    #: names each screen list (by |1-day return|, volume ratio, 8-K today) contributes
    screen_per_list: int = Field(default=25, gt=0)
    insider_short_days: int = Field(default=5, gt=0)
    insider_long_days: int = Field(default=30, gt=0)
    #: calendar days between a source's latest `known_at` and the as-of day, past which the
    #: pack marks the Form 4 and filing columns stale
    form4_stale_days: int = Field(default=7, ge=0)
    filings_stale_days: int = Field(default=7, ge=0)
    #: exhaustion: within this share of the 52-week high AND up at least `exhaustion_ret_3m`
    exhaustion_near_high: float = Field(default=0.02, ge=0)
    exhaustion_ret_3m: float = Field(default=0.5, gt=0)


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


def insider_flow(rows: Sequence[Form4Row], as_of: date, days: int) -> dict[str, float]:
    """Open-market insider buys and sells (unsigned dollars) in the last `days` calendar days
    by transaction date; a row dated after `as_of` is never counted."""
    cut = as_of - timedelta(days=days)
    use = [r for r in rows if r.code in OPEN_MARKET and cut < r.transaction_date <= as_of]
    usd = {"A": 0.0, "D": 0.0}
    for r in use:
        usd[r.acquired_disposed] = usd.get(r.acquired_disposed, 0.0) + r.shares * (r.price or 0.0)
    return {f"insider_buy_usd_{days}d": usd["A"], f"insider_sell_usd_{days}d": usd["D"]}


def staleness(latest: datetime | None, as_of: date, max_age_days: int) -> tuple[str, bool]:
    """(`known_at` date or "none", stale) for a source whose newest row is `latest`: stale
    when there is none, or it is more than `max_age_days` before `as_of`."""
    if latest is None:
        return "none", True
    known = latest.astimezone(UTC).date()
    return known.isoformat(), (as_of - known).days > max_age_days


def gap(opens: Mapping[date, float], closes: Mapping[date, float], as_of: date) -> float | None:
    """The `as_of` open over the previous session's close, minus one (none if either bar is
    missing: the gap is never stretched over a missing session)."""
    prior = _back(as_of, 1)
    if prior is None or as_of not in opens or prior not in closes or closes[prior] <= 0:
        return None
    return opens[as_of] / closes[prior] - 1


def exhausted(
    from_high: float | None, ret_3m: float | None, near_high: float, min_ret_3m: float
) -> str:
    """ "exhausted" when the close is within `near_high` of the 52-week high after a trailing
    3-month gain of at least `min_ret_3m`; blank otherwise, or when either input is missing."""
    if from_high is None or ret_3m is None:
        return ""
    return "exhausted" if from_high >= -near_high and ret_3m >= min_ret_3m else ""


#: SIC divisions by two-digit major group (the SEC's SIC manual): a coarse sector so the
#: analyst never has to guess one; the four-digit code sits beside it.
_SIC_DIVISIONS: tuple[tuple[int, str], ...] = (
    (9, "agriculture"), (14, "mining"), (17, "construction"), (39, "manufacturing"),
    (49, "transport/comms/utilities"), (51, "wholesale"), (59, "retail"),
    (67, "finance/insurance/real estate"), (89, "services"), (99, "public administration"),
)  # fmt: skip


def sic_division(sic: int | None) -> str:
    """The SIC division of a four-digit code, blank when there is none."""
    if sic is None or sic <= 0:
        return ""
    group = sic // 100 if sic >= 100 else sic
    return next((name for top, name in _SIC_DIVISIONS if group <= top), "")


def quarter_trend(derived: Sequence[DerivedFact], name: str) -> tuple[float, float] | None:
    """(latest quarter, the quarter just before it) of `name` from the discrete quarters
    known at the as-of; none unless both have a value and abut (a gap is not a trend)."""
    qs = sorted(
        (d for d in derived if d.name == name and d.basis == "quarter"),
        key=lambda d: d.period_end,
    )
    if len(qs) < 2:
        return None
    last, prev = qs[-1], qs[-2]  # the latest quarter even when null: no older trend stands in
    if last.value is None or prev.value is None or last.period_start is None:
        return None
    if (last.period_start - prev.period_end).days != 1:
        return None
    return last.value, prev.value


@dataclass(frozen=True)
class ScreenRow:
    """One name's inputs to the day's screen."""

    ticker: str
    ret_1d: float | None
    volume_ratio: float | None
    n_8k_today: int


def candidate_screen(rows: Sequence[ScreenRow], per_list: int) -> list[tuple[str, str]]:
    """The day's screen over the whole universe: the `per_list` largest |1-day return|, the
    `per_list` highest volume ratios, and the `per_list` largest movers among the names with an
    8-K today. Returns (ticker, why) sorted by |1-day return| (no return last), so the first
    rows are the day's biggest reactions; ties break on the ticker."""

    def top(use: list[ScreenRow], key: str) -> list[str]:
        if key == "ret":
            order = sorted(use, key=lambda r: (-abs(r.ret_1d or 0.0), r.ticker))
        else:
            order = sorted(use, key=lambda r: (-(r.volume_ratio or 0.0), r.ticker))
        return [r.ticker for r in order[:per_list]]

    moved = [r for r in rows if r.ret_1d is not None]
    lists = {
        "move": top(moved, "ret"),
        "volume": top([r for r in rows if r.volume_ratio is not None], "vol"),
        "8-K": top([r for r in moved if r.n_8k_today > 0], "ret"),
    }
    why: dict[str, list[str]] = {}
    for label, names in lists.items():
        for t in names:
            why.setdefault(t, []).append(label)
    by = {r.ticker: r for r in rows}
    keep = sorted(why, key=lambda t: (by[t].ret_1d is None, -abs(by[t].ret_1d or 0.0), t))
    return [(t, "+".join(why[t])) for t in keep]


def screen_section(
    screen: Sequence[tuple[str, str]],
    by_ticker: Mapping[str, Mapping[str, object]],
    n_universe: int,
    per_list: int,
) -> str:
    """The markdown screen table: every name in `screen` with its day columns and flags."""
    lines = [
        "",
        f"## Candidate screen (the whole universe of {n_universe}, {len(screen)} names)",
        "",
        f"Top {per_list} by |ret_1d|, top {per_list} by volume_ratio and the {per_list} biggest"
        " movers with an 8-K today, sorted by |ret_1d|. `screen_rank` in the CSV is the row"
        " number here; every number is in the CSV row.",
        "",
        "| # | ticker | why | ret_1d | gap | volume_ratio | 8-K today | sector | flags |",
        "|---|---|---|---|---|---|---|---|---|",
    ]

    def pct(v: object) -> str:
        return f"{v:+.1%}" if isinstance(v, float) else ""

    for i, (t, why) in enumerate(screen, 1):
        r = by_ticker[t]
        vr = r.get("volume_ratio")
        lines.append(
            f"| {i} | {t} | {why} | {pct(r.get('ret_1d'))} | {pct(r.get('gap'))} "
            f"| {f'{vr:.1f}x' if isinstance(vr, float) else ''} | {r.get('n_8k_today') or ''} "
            f"| {r.get('sic_division') or ''} | {r.get('exhaustion') or ''} |"
        )
    return "\n".join(lines) + "\n"


def recent_filings(rows: Sequence[tuple[datetime, str]], as_of: date, days: int) -> tuple[int, str]:
    """Count and the sorted distinct item codes of (known_at, items) rows in the last `days`."""
    cut = as_of - timedelta(days=days)
    use = [items for known, items in rows if cut < known.astimezone(UTC).date() <= as_of]
    codes = sorted({c for items in use for c in items.split(",") if c})
    return len(use), ",".join(codes)


def filings_since(known_ats: Sequence[datetime], since: datetime, until: datetime) -> int:
    """Filings accepted after `since` (the previous session's close) and by `until` (the
    pack's as-of instant): the day's own, including those filed after the close."""
    return sum(1 for k in known_ats if since < k <= until)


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
    holds_unknown: bool = False,
) -> str:
    """The markdown summary: data age per source, coverage, and the book's holdings. With
    `holds_unknown` the fills record exists but cannot be read: the section says so and is
    not split into held and not yet filled, which would read the book as flat (#3956)."""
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
        "Day columns: `ret_1d` (last session's return), `gap` (open over the previous close),"
        " `volume_ratio` (volume over the prior-session median), `n_8k_today` (8-Ks accepted"
        " since the previous close). `sic`/`sic_division` are the stored SEC industry code and"
        " its division. `insider_buy_usd_*` and `insider_sell_usd_*` are open-market dollars;"
        " `form4_stale` and `filings_stale` say the source's newest row is too old. `exhaustion`"
        " flags a close near its 52-week high after a large 3-month gain. `revenue_qoq` and"
        " `operating_cash_flow_qoq_change` compare the latest two abutting quarters. A blank is"
        " unknown (no stored row), never zero. `screen_rank` is the name's row in the candidate"
        " screen below.",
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
    if holds_unknown:
        lines.append("fills record unreadable: holdings unknown")
        return "\n".join(lines) + "\n"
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
