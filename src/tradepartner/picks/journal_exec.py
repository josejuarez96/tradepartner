"""Pure pieces of the journal's execution and exit records (#3887): implementation shortfall
per order, the written sell condition checked per held name and session, and how each exit
is classed. No store, no files: the figures in, the figures out. The edge is
`journal_exec_cmd.py`, run by the nightly journal step (never by the order path).

Records only: nothing here sizes, times or sends an order.
"""

from __future__ import annotations

import math
import re
from bisect import bisect_right
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date, datetime

from tradepartner.calendar import all_sessions

SHORTFALL = "implementation_shortfall"
CONDITION = "sell_condition_check"
EXIT = "sell_condition_exit"

#: how an exit is classed: the written condition, or one of the mechanical exits
STATED = "stated_condition"
MECHANICAL = ("aged_out", "stated_hold", "dropped_from_list", "side_flip", "liquidation", "guard")
UNKNOWN = "unknown"

#: condition states
MET, NOT_MET, UNCHECKED, UNKNOWN_STATE = "met", "not_met", "unchecked", "unknown"

_PRICE = re.compile(r"close\s+(below|above)\s+\$?(\d+(?:\.\d+)?)", re.IGNORECASE)
#: the analyst's `or at hold_days` tail: a time exit at the pick's own `hold_days: N`
_HOLD_DAYS = re.compile(r"(?:at|after|on|by)\s+hold_days", re.IGNORECASE)
_AFTER = re.compile(r"after\s+(\d+)\s+(?:trading\s+)?sessions?", re.IGNORECASE)


@dataclass(frozen=True)
class Condition:
    """The checkable clauses of one pick's written sell condition. `checked` is False when
    any part of the text is not one of the forms below: such a condition is never judged."""

    text: str
    below: float | None = None
    above: float | None = None
    sessions: int | None = None
    checked: bool = False
    #: the time clause came from the pick's own `hold_days: N` (`or at hold_days`): the desk's
    #: STATED plan, not the book's mechanical exit (`max_hold_sessions`, `aged_out`)
    stated_time_exit: bool = False


def sell_text(reason: str) -> str:
    """The `sell: ...` segment of a pick's reason (` | `-separated segments), or ''."""
    for part in reason.split("|"):
        head, sep, rest = part.partition(":")
        if sep and head.strip().lower() == "sell":
            return rest.strip()
    return ""


def hold_days(reason: str) -> int | None:
    """The pick's own `hold_days: N` segment (a positive whole number), or None."""
    for part in reason.split("|"):
        head, sep, rest = part.partition(":")
        if sep and head.strip().lower() == "hold_days":
            value = rest.strip()
            if value.isdecimal() and len(value) <= 4 and int(value) > 0:
                return int(value)
            return None
    return None


def parse_condition(text: str, hold: int | None = None) -> Condition:
    """Parse a written sell condition. Only these clauses are checkable, joined by `or`:
    `close below X`, `close above X` (a raw daily close; `$` allowed) and `after N sessions`
    (N completed sessions after the entry session). Anything else, including `and`, a
    repeated clause of the same kind or a non-positive number, leaves the condition
    unchecked: it is recorded as text and never guessed at. An `or at hold_days` clause reads
    the pick's own `hold_days: N` (`hold`) as `after N sessions`, N completed sessions after
    the entry session, the same count as the written form. It records the desk's STATED plan
    (`Condition.stated_time_exit`), never the book's mechanical exit (the profile's
    `max_hold_sessions`, `aged_out`), and nothing enforces it. Without a valid `hold` the
    clause cannot be read and the condition stays unchecked."""
    text = text.strip().rstrip(".").strip()
    if not text:
        return Condition("")
    below = above = None
    sessions = None
    stated = False
    clauses = [c.strip() for c in re.split(r"\s*,?\s+or\s+", text, flags=re.IGNORECASE)]
    if any(_HOLD_DAYS.fullmatch(c) for c in clauses) and (hold is None or hold <= 0):
        return Condition(text)
    for clause in clauses:
        if _HOLD_DAYS.fullmatch(clause):
            if sessions is not None or hold is None:
                return Condition(text)
            sessions = hold
            stated = True
            continue
        price = _PRICE.fullmatch(clause)
        after = _AFTER.fullmatch(clause)
        if price:
            value = float(price.group(2))
            if not (math.isfinite(value) and value > 0):
                return Condition(text)
            if price.group(1).lower() == "below":
                if below is not None:
                    return Condition(text)
                below = value
            else:
                if above is not None:
                    return Condition(text)
                above = value
        elif after:
            n = int(after.group(1))
            if n <= 0 or sessions is not None:
                return Condition(text)
            sessions = n
        else:
            return Condition(text)
    return Condition(text, below, above, sessions, True, stated)


def sessions_held(entry: date, session: date) -> int:
    """Completed sessions after the entry session up to `session` (0 on the entry day)."""
    days = all_sessions()
    return max(0, bisect_right(days, session) - bisect_right(days, entry))


def stated_time_exit_met(condition: Condition, entry: date, session: date) -> bool | None:
    """Whether the desk's stated time exit (`or at hold_days`) had come by `session`'s close:
    N completed sessions after entry. None when the condition has no such clause. This is the
    desk's plan as written, not an exit the book makes."""
    if not condition.checked or not condition.stated_time_exit or condition.sessions is None:
        return None
    return sessions_held(entry, session) >= condition.sessions


def condition_state(condition: Condition, entry: date, session: date, close: float | None) -> str:
    """Whether the condition was met at `session`'s close (pure). `close` must be that
    session's own close, known by the session's end, on the same share basis as the
    written prices (the caller passes None after a split since entry). A clause whose
    input is missing never fires: with a price clause and no usable close the state is
    `unknown` unless another clause is met."""
    if not condition.checked:
        return UNCHECKED
    time_met = condition.sessions is not None and sessions_held(entry, session) >= (
        condition.sessions
    )
    needs_price = condition.below is not None or condition.above is not None
    price_met = False
    usable = close is not None and math.isfinite(close) and close > 0
    if usable and close is not None:
        price_met = (condition.below is not None and close < condition.below) or (
            condition.above is not None and close > condition.above
        )
    if time_met or price_met:
        return MET
    return UNKNOWN_STATE if needs_price and not usable else NOT_MET


def shortfall(
    *,
    decision: float,
    opening: float,
    fill: float | None,
    deadline_close: float | None,
    intended_quantity: float,
    filled_quantity: float,
    side: str,
    submit_at: datetime,
    fill_at: datetime | None,
    requested_notional: float | None = None,
) -> dict[str, object] | None:
    """The implementation shortfall of one order in dollars, positive when the price moved
    against the intended side (pure), split three ways that sum to the whole:

    - overnight delay: intended shares times (open - decision close),
    - execution: filled shares times (average fill - open),
    - missed exposure: unfilled shares times (deadline close - open), the deadline being
      the next session's close; None when that close is missing.

    A buy by notional intends `notional / open` shares. Each part is also given in basis
    points of the intended shares at the decision close. None for an invalid input
    (non-finite or non-positive price, negative or overfilled size, unknown side, a fill
    without its price or time): the caller names the skip."""
    sign = {"buy": 1.0, "sell": -1.0}.get(side)
    if sign is None:
        return None
    for v in (decision, opening, intended_quantity, filled_quantity):
        if not math.isfinite(v):
            return None
    if decision <= 0 or opening <= 0 or intended_quantity <= 0 or filled_quantity < 0:
        return None
    if requested_notional is not None and not (
        math.isfinite(requested_notional) and requested_notional > 0
    ):
        return None
    for p in (fill, deadline_close):
        if p is not None and not (math.isfinite(p) and p > 0):
            return None
    if filled_quantity > 0 and (fill is None or fill_at is None):
        return None
    filled_notional = filled_quantity * fill if fill is not None and filled_quantity > 0 else 0.0
    if requested_notional is None:
        if filled_quantity > intended_quantity * (1 + 1e-6):
            return None
        missed = intended_quantity - filled_quantity
    else:
        missed = max(0.0, requested_notional - filled_notional) / opening
    overnight = sign * intended_quantity * (opening - decision)
    execution = sign * filled_quantity * (fill - opening) if fill is not None else 0.0
    miss = sign * missed * (deadline_close - opening) if deadline_close is not None else None
    base = intended_quantity * decision

    def bps(x: float | None) -> float | None:
        return None if x is None else round(x / base * 1e4, 3)

    out: dict[str, object] = {
        "decision_price": decision,
        "open_price": opening,
        "submit_at": submit_at.isoformat(),
        "fill_price": fill,
        "fill_at": fill_at.isoformat() if fill_at else None,
        "deadline_close": deadline_close,
        "intended_quantity": round(intended_quantity, 6),
        "intended_quantity_basis": (
            "requested notional / open" if requested_notional is not None else "requested shares"
        ),
        "requested_notional": requested_notional,
        "filled_quantity": filled_quantity,
        "filled_notional": round(filled_notional, 6),
        "overnight_delay": round(overnight, 6),
        "execution": round(execution, 6),
        "missed_exposure": None if miss is None else round(miss, 6),
        "overnight_delay_bps": bps(overnight),
        "execution_bps": bps(execution),
        "missed_exposure_bps": bps(miss),
    }
    if any(isinstance(v, float) and not math.isfinite(v) for v in out.values()):
        return None
    return out


def exit_kind(codes: Sequence[str], state_at_decision: str) -> str:
    """Class an exit from the intervention codes recorded for it (pure). A liquidation or
    guard wins, then `aged_out` and `side_flip` (the hold limit or the list's side forced
    it, whatever the condition said). A name the list dropped is the written condition only
    when that condition was met at the decision close the list was drawn from
    (`state_at_decision`), else a discretionary `dropped_from_list`. No recorded code:
    `unknown`. The condition being met when the name left is never enough on its own."""
    if "liquidation" in codes:
        return "liquidation"
    if any(c.startswith("guard_") for c in codes):
        return "guard"
    if "sell_condition" in codes:  # `picks run` / `picks manage` enforced the condition (#3941)
        return STATED
    for code in ("stated_hold", "aged_out", "side_flip"):
        if code in codes:
            return code
    if "dropped_from_list" in codes:
        return STATED if state_at_decision == MET else "dropped_from_list"
    return UNKNOWN
