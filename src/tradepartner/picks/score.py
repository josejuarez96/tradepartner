"""Pure scoring of the pick book from stored prices (no broker, no I/O).

The same engine scores the book, each benchmark and each random control path, so they
share one basis: entries at the official open of the session after a list, exits and
rebalances at that open too, a cost haircut in bp on every traded dollar, cash dividends
credited to the holder on the ex-date (held as cash, not reinvested), marks at the close.
A split multiplies the held shares by its ratio on the ex-date. A held name with no close
on a day is carried at its last close and flagged; one the store records as delisted is
closed out at its effective date (zero for a bankruptcy, else the last close: the store
holds no recovery value). A name with no open on an entry day is skipped (stays cash).

Weights are signed: a negative weight is a short. Held shares go negative, so a short earns
the negative of the price move, pays the dividend on the ex-date, and a split scales it like
a long. A daily book is the same engine with a rebalance on most sessions. Borrow fees and
the rebate on short proceeds are not modelled (the cost haircut is the only friction).
"""

from __future__ import annotations

import math
import random
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime
from itertools import pairwise

#: Fixed passes sizing a rebalance against its own two-sided cost; each shrinks the error by
#: the cost rate, so a few leave it far below a cent.
_COST_PASSES = 4

#: ticker -> session -> price
Series = Mapping[str, Mapping[date, float]]


@dataclass(frozen=True)
class Rebalance:
    """Target weights to hold from `session`'s open. With `close_only`, the holdings not
    named in `weights` are sold at that open and every other holding keeps its shares (no
    resizing): an exit between lists, not a rebalance."""

    session: date
    weights: Mapping[str, float]
    close_only: bool = False


@dataclass(frozen=True)
class Market:
    """Stored prices by ticker: raw opens and closes, cash dividends per share and split
    ratios (new shares per old) by ex-date, and delistings as ticker -> (effective date,
    whether it was a bankruptcy)."""

    opens: Series
    closes: Series
    dividends: Series
    splits: Series
    delisted: Mapping[str, tuple[date, bool]]


@dataclass(frozen=True)
class Scored:
    """The daily close equity, each rebalance's one-way turnover (share of equity), and
    the held names carried without a price: ticker -> days carried. `gross` and `net` are the
    day's close exposure as a share of equity (sum of absolute values, and signed sum)."""

    equity: dict[date, float]
    turnover: list[float]
    carried: dict[str, int]
    delisted: dict[str, date]
    gross: dict[date, float]
    net: dict[date, float]
    no_open: dict[str, int] = field(default_factory=dict)
    min_cash: float = 0.0
    cash_by_day: dict[date, float] = field(default_factory=dict)
    shares_by_day: dict[date, dict[str, float]] = field(default_factory=dict)


@dataclass(frozen=True)
class ResumedState:
    """The holding a `simulate` run continues from at the start of its first day: the cash,
    the held shares and each held name's last mark (its last close, or its entry price). A
    resumed run over the remaining `days` yields the same daily rows as the full run would."""

    cash: float
    shares: Mapping[str, float]
    last: Mapping[str, float]


def simulate(
    plan: Sequence[Rebalance],
    market: Market,
    days: Sequence[date],
    start_cash: float,
    cost_bp: float,
    *,
    resume: ResumedState | None = None,
) -> Scored:
    """Hold `plan` over `days` (sorted sessions). See the module docstring. With `resume`,
    the run starts from that holding at `days[0]`'s open instead of `start_cash` in cash."""
    cash = resume.cash if resume is not None else start_cash
    shares: dict[str, float] = dict(resume.shares) if resume is not None else {}
    last: dict[str, float] = dict(resume.last) if resume is not None else {}
    by_day = {r.session: r for r in plan}
    equity: dict[date, float] = {}
    turnover: list[float] = []
    carried: dict[str, int] = {}
    gone: dict[str, date] = {}
    gross: dict[date, float] = {}
    net: dict[date, float] = {}
    no_open: dict[str, int] = {}
    min_cash = 0.0
    cash_by_day: dict[date, float] = {}
    shares_by_day: dict[date, dict[str, float]] = {}
    opens, closes = market.opens, market.closes
    started = resume is not None  # a resumed run already began, so its first day is scored
    for day in days:
        for t in list(shares):
            ratio = market.splits.get(t, {}).get(day)
            if ratio:
                shares[t] *= ratio
                last[t] = last.get(t, 0.0) / ratio
            cash += shares[t] * market.dividends.get(t, {}).get(day, 0.0)
            end = market.delisted.get(t)
            if end is not None and day >= end[0] and day not in closes.get(t, {}):
                cash += 0.0 if end[1] else shares[t] * last.get(t, 0.0)
                del shares[t]
                gone[t] = day
        if day in by_day:
            started = True
            wanted = by_day[day].weights
            # a held name with no open cannot be traded: it is kept as it is and flagged,
            # never sold or resized at a stale close
            locked = {t for t in shares if day not in opens.get(t, {})}
            for t in locked:
                no_open[t] = no_open.get(t, 0) + 1
            px = {t: opens.get(t, {}).get(day, last.get(t, 0.0)) for t in set(shares) | set(wanted)}
            eq = cash + sum(q * px[t] for t, q in shares.items())
            free = {t: w for t, w in wanted.items() if t not in locked}
            fit = eq
            new: dict[str, float] = {}
            traded = 0.0
            kept = sum(abs(shares[t] * px[t]) for t in locked)  # a kept holding uses up its value
            if by_day[day].close_only:
                new = {t: q for t, q in shares.items() if t in wanted or t in locked}
                traded = sum(abs(q * px[t]) for t, q in shares.items() if t not in new)
            for _ in range(0 if by_day[day].close_only else _COST_PASSES):
                # size against the two-sided cost of the trade itself
                want = {t: w * fit for t, w in free.items() if day in opens.get(t, {})}
                room = max(fit - kept, 0.0)
                gross_want = sum(abs(v) for v in want.values())
                scale = min(1.0, room / gross_want) if gross_want > 0 else 1.0
                new = {t: v * scale / px[t] for t, v in want.items()}
                new.update({t: shares[t] for t in locked})
                traded = sum(
                    abs((new.get(t, 0.0) - shares.get(t, 0.0)) * px[t])
                    for t in set(shares) | set(new)
                )
                fit = eq - traded * cost_bp / 1e4
            for t in set(shares) | set(new):
                cash -= (new.get(t, 0.0) - shares.get(t, 0.0)) * px[t]
            cash -= traded * cost_bp / 1e4
            min_cash = min(min_cash, cash)
            for t in new:
                if t not in shares:
                    last[t] = px[t]
            shares = new
            turnover.append(traded / 2 / eq if eq else 0.0)
        for t in shares:
            if day in closes.get(t, {}):
                last[t] = closes[t][day]
            else:
                carried[t] = carried.get(t, 0) + 1
        if started:
            value = sum(q * last.get(t, 0.0) for t, q in shares.items())
            equity[day] = cash + value
            cash_by_day[day] = cash
            shares_by_day[day] = dict(shares)
            if equity[day] > 0:
                gross[day] = sum(abs(q * last.get(t, 0.0)) for t, q in shares.items()) / equity[day]
                net[day] = value / equity[day]
    return Scored(
        equity, turnover, carried, gone, gross, net, no_open, min_cash, cash_by_day, shares_by_day
    )


def max_drawdown(values: Sequence[float]) -> float:
    """Largest peak-to-trough fall as a fraction of the peak."""
    peak, worst = 0.0, 0.0
    for v in values:
        peak = max(peak, v)
        if peak > 0:
            worst = max(worst, (peak - v) / peak)
    return worst


def beta(returns: Sequence[float], market: Sequence[float]) -> float | None:
    """Slope of `returns` on `market` (None when the market never moves or is too short)."""
    n = len(returns)
    if n != len(market) or n < 2:
        return None
    mr, mm = sum(returns) / n, sum(market) / n
    var = sum((m - mm) ** 2 for m in market)
    if var == 0:
        return None
    return sum((r - mr) * (m - mm) for r, m in zip(returns, market, strict=True)) / var


def daily_returns(equity: Mapping[date, float]) -> dict[date, float]:
    """Close-to-close returns by day."""
    days = sorted(equity)
    return {b: equity[b] / equity[a] - 1 for a, b in pairwise(days) if equity[a]}


def draw_paths(
    plan: Sequence[Rebalance],
    universe_on: Mapping[date, Sequence[str]],
    paths: int,
    seed: int,
    short_universe_on: Mapping[date, Sequence[str]] | None = None,
) -> list[list[Rebalance]]:
    """`paths` random plans: each rebalance the same number of long and short names and the
    same signed weights as the book, on names drawn from that session's eligible universe
    (shorts from `short_universe_on` when given, else the same pool; a name is never both).
    Reproducible from `seed` (each session and path has its own generator)."""
    out: list[list[Rebalance]] = [[] for _ in range(paths)]
    for rb in plan:
        pool = sorted(universe_on.get(rb.session, ()))
        weights = list(rb.weights.values())
        n_short = sum(1 for w in weights if w < 0)
        short_pool = (
            pool
            if short_universe_on is None
            else sorted(set(short_universe_on.get(rb.session, ())) & set(pool))
        )
        for k in range(paths):
            rng = random.Random(f"{seed}|{rb.session.isoformat()}|{k}")
            shorts = rng.sample(short_pool, min(n_short, len(short_pool))) if n_short else []
            rest = [t for t in pool if t not in set(shorts)]
            longs = rng.sample(rest, min(len(weights) - n_short, len(rest)))
            long_names, short_names = iter(longs), iter(shorts)
            chosen: dict[str, float] = {}
            for w in weights:
                name = next(short_names if w < 0 else long_names, None)
                if name is not None:
                    chosen[name] = w
            out[k].append(Rebalance(rb.session, chosen))
    return out


def percentile(value: float, sample: Sequence[float]) -> float:
    """Share of `sample` strictly below `value` (0 to 1); 0.5 for an empty sample."""
    return sum(1 for x in sample if x < value) / len(sample) if sample else 0.5


# Probability forecasts are scored separately from the portfolio simulation above.
@dataclass(frozen=True)
class Forecast:
    """One resolved binary claim and the two instants needed for a causal baseline."""

    probability: float
    outcome: int
    forecast_at: datetime
    resolved_at: datetime
    book: str
    status: str


@dataclass(frozen=True)
class Reliability:
    """Calibration within a configured half-open bucket (last bucket includes its end)."""

    low: float
    high: float
    n: int
    mean_probability: float | None
    observed: float | None


@dataclass(frozen=True)
class ForecastScores:
    """Mean proper scores; lower is better. Empty groups have no mean."""

    n: int
    brier: float | None
    log_loss: float | None
    half_brier: float | None
    half_log_loss: float | None
    base_brier: float | None
    base_log_loss: float | None
    reliability: tuple[Reliability, ...]


def _forecast_loss(probability: float, outcome: int) -> tuple[float, float]:
    p = min(max(probability, 1e-6), 1 - 1e-6)
    return (probability - outcome) ** 2, -(outcome * math.log(p) + (1 - outcome) * math.log1p(-p))


def score_forecasts(
    rows: Sequence[Forecast],
    bucket_edges: Sequence[float],
    *,
    history: Sequence[Forecast] | None = None,
) -> ForecastScores:
    """Score resolved claims, using only outcomes resolved before each forecast was made.

    ``history`` is the full desk ledger when scoring a status or book subset. It keeps
    the prior base rate identical across aggregate and split tables.
    """
    edges = tuple(bucket_edges)
    if (
        len(edges) < 2
        or edges[0] != 0
        or edges[-1] != 1
        or any(not 0 <= a < b <= 1 for a, b in pairwise(edges))
    ):
        raise ValueError("bucket edges must increase from 0 to 1")
    past = rows if history is None else history
    for r in (*past, *rows):
        if not 0 <= r.probability <= 1 or not math.isfinite(r.probability):
            raise ValueError("forecast probability must be finite and in [0, 1]")
        if r.outcome not in (0, 1):
            raise ValueError("forecast outcome must be binary")
    sums = [0.0] * 6
    for r in rows:
        earlier = [
            q.outcome
            for q in past
            if q.forecast_at < r.forecast_at and q.resolved_at < r.forecast_at
        ]
        base = sum(earlier) / len(earlier) if earlier else 0.5
        for i, p in enumerate((r.probability, 0.5, base)):
            brier, log_loss = _forecast_loss(p, r.outcome)
            sums[2 * i] += brier
            sums[2 * i + 1] += log_loss
    reliability = []
    for i, (low, high) in enumerate(pairwise(edges)):
        subset = (
            [r for r in rows if low <= r.probability <= high]
            if i == len(edges) - 2
            else [r for r in rows if low <= r.probability < high]
        )
        n = len(subset)
        reliability.append(
            Reliability(
                low,
                high,
                n,
                sum(r.probability for r in subset) / n if n else None,
                sum(r.outcome for r in subset) / n if n else None,
            )
        )
    values = [s / len(rows) if rows else None for s in sums]
    return ForecastScores(
        len(rows),
        values[0],
        values[1],
        values[2],
        values[3],
        values[4],
        values[5],
        tuple(reliability),
    )
