"""Pure shadow management plans and paired daily comparisons (#3894).

Every shadow book starts from the same stored lists, the same entry session (the open of
the session after the list date) and the same cost haircut as the real book's score. Only
the management rule differs:

- `equal`: the real book's own plan, built exactly as `picks report` builds it
  (`effective_targets` under the profile's hold limit). It is the control: it should track
  the real book, and its gap to the real book measures the fill and data basis, not a rule.
- `inverse_vol`: each signed leg's gross split by inverse forecast volatility from the
  list's own `risk_at_list` row. A leg with a name missing a usable vol keeps its weights.
- `fixed_hold`: a name is closed at the open once it has been held its stated `hold_days`
  sessions (the same count as the book's `aged_out`); it stays out while lists keep naming
  it. A pick with no stated `hold_days` keeps the real rule.
- `stated_exit`: a name is closed at the open after the close at which its written sell
  condition (the journal's parser on the reason's `sell:` segment, given the pick's own
  `hold_days` as the journal gives it, #3927) was met; it stays out while lists keep
  naming it. Only the previous session's close is read, never a later one, and a split
  since the list (known by then) leaves the price clause unchecked, as in the journal.

Between lists an exit only sells the exited name (`Rebalance.close_only`); the other
holdings keep their shares, so the exit variants differ from the real rule by the exit
alone, not by extra rebalancing.

None of them is promoted by its record: the report gives every variant's paired daily
difference with its standard error and never names a best book.
"""

from __future__ import annotations

import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date
from statistics import mean, stdev

from tradepartner.calendar import next_session
from tradepartner.picks import journal_exec
from tradepartner.picks.rules import PickList, effective_targets
from tradepartner.picks.score import Market, Rebalance, daily_returns

VARIANTS = ("equal", "inverse_vol", "fixed_hold", "stated_exit")
_HOLD = re.compile(r"(?:^|\|)\s*hold_days:\s*(\d{1,4})\s*(?:\||$)", re.IGNORECASE)


def stated_hold(reason: str) -> int | None:
    """The positive `hold_days: N` segment, if the stored reason states one."""
    match = _HOLD.search(reason)
    if match is None:
        return None
    value = int(match.group(1))
    return value if value > 0 else None


def real_plan(lists: Sequence[PickList], max_hold: int | None) -> list[Rebalance]:
    """The real book's plan as its score builds it: each list's effective targets from the
    open of the session after its date."""
    return [
        Rebalance(next_session(x.list_date), w)
        for x, w in zip(lists, effective_targets(lists, max_hold), strict=True)
    ]


def inverse_weights(weights: Mapping[str, float], vols: Mapping[str, float]) -> dict[str, float]:
    """Split each signed leg's existing gross by inverse forecast volatility.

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
    split_seen: Mapping[str, Mapping[date, date]] | None = None,
) -> dict[str, list[Rebalance]]:
    """Every variant's plan from the same lists and entry sessions (`days` sorted).

    An exit decided at a close changes the next session's open target. The decision for
    `day`'s open reads only the previous session's close. A condition without a checkable
    form, or a pick without a stated hold, keeps the real rule's target. `split_seen` maps
    ticker -> split ex-date -> the session by whose end the split was known (default: its
    ex-date): a split counts for a decision only once it was known.
    """
    seen = (
        split_seen
        if split_seen is not None
        else {t: {ex: ex for ex in by_ex} for t, by_ex in market.splits.items()}
    )
    plans: dict[str, list[Rebalance]] = {name: [] for name in VARIANTS}
    if not lists:
        return plans
    real = real_plan(lists, max_hold)
    by_entry = {rb.session: (x, rb.weights) for x, rb in zip(lists, real, strict=True)}
    current: PickList | None = None
    active: Mapping[str, float] = {}
    entered: dict[str, date] = {}
    held_out: set[str] = set()  # closed by the stated condition, out while still listed
    aged: set[str] = set()  # closed at the stated hold, out while still listed
    previous: date | None = None
    for day in days:
        changed = False
        if day in by_entry:
            current, active = by_entry[day]
            # a name that left the list (or flipped side, which `effective_targets` drops
            # for a session) is forgotten; one still listed keeps its entry and exit state
            entered = {t: entered.get(t, day) for t in active}
            held_out &= set(active)
            aged &= set(active)
            changed = True
            plans["equal"].append(Rebalance(day, dict(active)))
            plans["inverse_vol"].append(
                Rebalance(day, inverse_weights(active, risk.get(current.list_date, {})))
            )
        if current is None:
            previous = day
            continue
        for pick in current.picks:
            ticker = pick.ticker
            if ticker not in active:
                continue
            hold = stated_hold(pick.reason)
            if hold is not None and journal_exec.sessions_held(entered[ticker], day) >= hold:
                aged.add(ticker)
            if previous is None or previous < entered[ticker] or ticker in held_out:
                continue
            # the pick's own `hold_days`, as the real book checks it, so the desk's
            # `close below X, or at hold_days` parses (#3927) and the variant exits on it
            condition = journal_exec.parse_condition(
                journal_exec.sell_text(pick.reason), journal_exec.hold_days(pick.reason)
            )
            close = market.closes.get(ticker, {}).get(previous)
            # the written prices are on the list date's share basis
            if any(
                current.list_date < ex <= previous and known <= previous
                for ex, known in seen.get(ticker, {}).items()
            ):
                close = None
            state = journal_exec.condition_state(condition, entered[ticker], previous, close)
            if state == journal_exec.MET:
                held_out.add(ticker)
        fixed = {t: w for t, w in active.items() if t not in aged}
        stated = {t: w for t, w in active.items() if t not in held_out}
        for name, weights in (("fixed_hold", fixed), ("stated_exit", stated)):
            if changed:
                plans[name].append(Rebalance(day, weights))
            elif weights != plans[name][-1].weights:
                plans[name].append(Rebalance(day, weights, close_only=True))
        previous = day
    return plans


@dataclass(frozen=True)
class PairedDifference:
    """Close-to-close return differences (shadow minus base) on the sessions both have."""

    n: int
    mean_daily_difference: float | None
    standard_error: float | None


def paired_report(base: Mapping[date, float], shadow: Mapping[date, float]) -> PairedDifference:
    """Mean shadow minus base daily return over their common sessions, with its paired
    standard error (sample sd over root n; None below two pairs)."""
    common = sorted(base.keys() & shadow.keys())
    base_returns = daily_returns({d: base[d] for d in common})
    shadow_returns = daily_returns({d: shadow[d] for d in common})
    paired = [
        shadow_returns[d] - base_returns[d] for d in sorted(base_returns.keys() & shadow_returns)
    ]
    n = len(paired)
    return PairedDifference(
        n, mean(paired) if paired else None, stdev(paired) / math.sqrt(n) if n > 1 else None
    )
