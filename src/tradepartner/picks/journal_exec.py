"""Pure execution shortfall and written sell-condition rules for nightly journal rows."""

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


@dataclass(frozen=True)
class Condition:
    """The checkable clauses found in one pick's written sell condition."""

    text: str
    below: float | None = None
    above: float | None = None
    sessions: int | None = None
    checked: bool = False


def parse_condition(reason: str) -> Condition:
    """Accept only close thresholds and session counts, joined by `or`."""
    found = re.search(r"(?:^|\|)\s*sell:\s*([^|]+)", reason, re.IGNORECASE)
    text = found.group(1).strip() if found else ""
    hold = re.search(r"(?:^|\|)\s*hold_days:\s*(\d+)\s*(?=\||$)", reason, re.IGNORECASE)
    below = above = None
    sessions = int(hold.group(1)) if hold else None
    valid = bool(text or hold)
    for clause in re.split(r"\s*,?\s+or\s+", text, flags=re.IGNORECASE) if text else []:
        match = re.fullmatch(r"close\s+(below|above)\s+(\d+(?:\.\d+)?)", clause, re.IGNORECASE)
        period = re.fullmatch(r"after\s+(\d+)\s+sessions?", clause, re.IGNORECASE)
        if match:
            price = float(match.group(2))
            if price <= 0 or not math.isfinite(price):
                valid = False
            elif match.group(1).lower() == "below":
                below = price
            else:
                above = price
        elif period:
            value = int(period.group(1))
            if value <= 0 or (sessions is not None and sessions != value):
                valid = False
            sessions = value
        else:
            valid = False
    if sessions is not None and sessions <= 0:
        valid = False
    return Condition(
        text or (f"hold_days: {sessions}" if hold else ""), below, above, sessions, valid
    )


def condition_state(
    condition: Condition,
    session: date,
    entry: date,
    close: float | None,
    close_session: date | None,
) -> str:
    """Evaluate using a close from this session only; unknown data never fires a clause."""
    if not condition.checked:
        return "unchecked"
    days = all_sessions()
    held = max(0, bisect_right(days, session) - bisect_right(days, entry))
    time_met = condition.sessions is not None and held >= condition.sessions
    price_needed = condition.below is not None or condition.above is not None
    price_ok = close is not None and math.isfinite(close) and close > 0 and close_session == session
    price_met = False
    if price_ok and close is not None:
        price_met = (condition.below is not None and close < condition.below) or (
            condition.above is not None and close > condition.above
        )
    if time_met or price_met:
        return "met"
    return "unknown" if price_needed and not price_ok else "not_met"


def shortfall(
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
    """Dollar cost split, positive when price movement hurts the intended side."""
    values = [decision, opening, intended_quantity, filled_quantity]
    if any(not math.isfinite(v) for v in values) or decision <= 0 or opening <= 0:
        return None
    if intended_quantity <= 0 or filled_quantity < 0:
        return None
    if requested_notional is None and filled_quantity > intended_quantity + 1e-6:
        return None
    if requested_notional is not None and (
        not math.isfinite(requested_notional) or requested_notional <= 0
    ):
        return None
    if fill is not None and (not math.isfinite(fill) or fill <= 0):
        return None
    if deadline_close is not None and (not math.isfinite(deadline_close) or deadline_close <= 0):
        return None
    sign = 1 if side == "buy" else -1 if side == "sell" else 0
    if sign == 0:
        return None
    if filled_quantity and (fill is None or fill_at is None):
        return None
    filled_notional = filled_quantity * fill if fill is not None else 0.0
    missed = (
        max(0.0, requested_notional - filled_notional) / opening
        if requested_notional is not None
        else intended_quantity - filled_quantity
    )
    result: dict[str, object] = {
        "decision_price": decision,
        "open_price": opening,
        "submit_at": submit_at.isoformat(),
        "fill_price": fill,
        "fill_at": fill_at.isoformat() if fill_at else None,
        "deadline_close": deadline_close,
        "intended_quantity": intended_quantity,
        "filled_quantity": filled_quantity,
        "intended_notional": requested_notional
        if requested_notional is not None
        else intended_quantity * opening,
        "filled_notional": filled_notional,
        "intended_quantity_basis": "notional_at_open"
        if requested_notional is not None
        else "requested_shares",
        "overnight_delay": sign * intended_quantity * (opening - decision),
        "execution": sign * filled_quantity * (fill - opening) if fill is not None else 0.0,
        "missed_exposure": sign * missed * (deadline_close - opening)
        if deadline_close is not None
        else None,
    }
    if any(not math.isfinite(value) for value in result.values() if isinstance(value, float)):
        return None
    return result


def exit_kind(codes: Sequence[str], condition_state_at_exit: str) -> str:
    """Classify an actual exit conservatively from its recorded intervention reason."""
    for code in ("liquidation", "aged_out", "dropped_from_list", "guard"):
        if any(c == code or (code == "guard" and c.startswith("guard_")) for c in codes):
            return code
    # A condition being true when the position vanished does not establish why it
    # vanished. Only an explicit reason may attribute an exit to the written rule.
    return "stated_condition" if "stated_condition" in codes else "unknown"
