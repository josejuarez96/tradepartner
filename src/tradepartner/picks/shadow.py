"""Pure shadow management plans and paired daily comparisons (#3894)."""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from statistics import mean, stdev

from tradepartner.backtest.portfolio import target_weights
from tradepartner.calendar import next_session
from tradepartner.picks import journal_exec
from tradepartner.picks.rules import PickList, effective_targets
from tradepartner.picks.score import Market, Rebalance, daily_returns

VARIANTS = ("equal", "inverse_vol", "fixed_hold", "stated_exit")
_HOLD = re.compile(r"(?:^|\|)\s*hold_days:\s*(\d+)\s*(?:\||$)", re.IGNORECASE)


def stated_hold(reason: str) -> int | None:
    """The positive hold_days segment, if the stored reason states one."""
    match = _HOLD.search(reason)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value > 0 else None


def inverse_weights(weights: Mapping[str, float], vols: Mapping[str, float]) -> dict[str, float]:
    """Split each signed leg's existing gross equally by inverse forecast volatility.

    A missing, zero or invalid vol keeps that leg's original weights; no estimate is
    invented from later prices.
    """
    out: dict[str, float] = {}
    for sign in (1, -1):
        leg = {t: abs(w) for t, w in weights.items() if w * sign > 0}
        if not leg:
            continue
        if any(t not in vols or not math.isfinite(vols[t]) or vols[t] <= 0 for t in leg):
            out.update({t: sign * w for t, w in leg.items()})
            continue
        reciprocal = {t: 1 / vols[t] for t in leg}
        total = math.fsum(reciprocal.values())
        gross = math.fsum(leg.values())
        out.update({t: sign * gross * v / total for t, v in reciprocal.items()})
    return out


def build_plans(
    lists: Sequence[PickList],
    risk: Mapping[date, Mapping[str, float]],
    market: Market,
    days: Sequence[date],
    max_hold: int | None,
) -> dict[str, list[Rebalance]]:
    """Build all policy plans with the same lists and first entry sessions.

    A close signal changes the next session's open target. A condition without a
    checkable form, or a hold without stated hold_days, keeps the current target.
    """
    plans: dict[str, list[Rebalance]] = {name: [] for name in VARIANTS}
    if not lists:
        return plans
    equal = effective_targets(lists, max_hold)
    by_entry = {next_session(x.list_date): (x, w) for x, w in zip(lists, equal, strict=True)}
    current: PickList | None = None
    active: dict[str, float] = {}
    entered: dict[str, date] = {}
    removed: set[str] = set()
    previous: date | None = None
    for day in days:
        changed = False
        if day in by_entry:
            current, active = by_entry[day]
            if active and all(w > 0 for w in active.values()) and len(set(active.values())) == 1:
                # The ordinary equal long book uses portfolio.py's construction.
                gross = math.fsum(active.values())
                active = {
                    t: w * gross
                    for t, w in target_weights(dict.fromkeys(active, 0.0), 1.0, "equal").items()
                }
            removed.clear()
            entered = {
                p.ticker: entered.get(p.ticker, day) for p in current.picks if p.ticker in active
            }
            changed = True
            plans["equal"].append(Rebalance(day, dict(active)))
            plans["inverse_vol"].append(
                Rebalance(day, inverse_weights(active, risk.get(current.list_date, {})))
            )
        if current is None:
            previous = day
            continue
        fixed = dict(active)
        stated = {t: w for t, w in active.items() if t not in removed}
        for pick in current.picks:
            ticker = pick.ticker
            if ticker not in active:
                continue
            held = stated_hold(pick.reason)
            if held is not None and journal_exec.sessions_held(entered[ticker], day) >= held:
                fixed.pop(ticker, None)
            if previous is not None and previous >= entered[ticker] and ticker not in removed:
                condition = journal_exec.parse_condition(
                    pick.sell_condition or journal_exec.sell_text(pick.reason)
                )
                close = market.closes.get(ticker, {}).get(previous)
                if any(current.list_date < ex <= previous for ex in market.splits.get(ticker, {})):
                    close = None
                if (
                    journal_exec.condition_state(condition, entered[ticker], previous, close)
                    == journal_exec.MET
                ):
                    removed.add(ticker)
                    stated.pop(ticker, None)
        if changed or not plans["fixed_hold"] or fixed != plans["fixed_hold"][-1].weights:
            plans["fixed_hold"].append(Rebalance(day, fixed))
        if changed or not plans["stated_exit"] or stated != plans["stated_exit"][-1].weights:
            plans["stated_exit"].append(Rebalance(day, stated))
        previous = day
    return plans


@dataclass(frozen=True)
class PairedDifference:
    """Close-to-close return differences on sessions shared with the real book."""

    n: int
    mean_daily_difference: float | None
    standard_error: float | None


def paired_report(real: Mapping[date, float], shadow: Mapping[date, float]) -> PairedDifference:
    """Mean shadow minus real daily return and its paired standard error."""
    common = sorted(real.keys() & shadow.keys())
    real_returns = daily_returns({d: real[d] for d in common})
    shadow_returns = daily_returns({d: shadow[d] for d in common})
    paired = [shadow_returns[d] - real_returns[d] for d in sorted(real_returns)]
    n = len(paired)
    return PairedDifference(
        n, mean(paired) if paired else None, stdev(paired) / math.sqrt(n) if n > 1 else None
    )
