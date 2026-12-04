"""Each pick's own stated exit, enforced (#3941): the `hold_days: N` it states and the
checkable sell condition it writes (`journal_exec.parse_condition`, #3927). Pure: lists and
closes in, the names due to close out. The edges are `picks run` and `picks manage`.

The count is #3927's: a pick entered at session E has held N sessions at the close of the
N-th session after E (`journal_exec.sessions_held`), so a 3-session hold entered 12-03 is
due at the 12-08 close and closes at the 12-09 open. The entry is the session after the
first list of the unbroken run of lists that names the pick at the same sign, as
`rules.aged_out` counts it, so a desk that names a pick again every day never resets its
clock, and a name closed this way stays out until a list drops it.

The terms in force at a session's close are the latest list dated before that session that
names the pick (a list dated that day is drawn from that close; its terms apply from the
next session), as the journal reads them. A price clause is checked only on the close of a
session known by the run, on the share basis of the list that wrote it: a split that went
ex since that list leaves the price clause unchecked. An unparseable condition is never
guessed at: its clauses do nothing, while a valid `hold_days` is still the pick's stated
hold.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import date

from tradepartner.calendar import all_sessions, next_session
from tradepartner.picks import journal_exec
from tradepartner.picks.rules import Pick, PickList

STATED_HOLD = "stated_hold"
SELL_CONDITION = "sell_condition"


@dataclass(frozen=True)
class Due:
    """A name the book closes whatever the list says, why, and when that became known."""

    ticker: str
    code: str  # STATED_HOLD or SELL_CONDITION
    on: date  # the session whose close made it due
    detail: str


def entry_session(lists: Sequence[PickList], ticker: str) -> tuple[date, bool] | None:
    """The entry session of `ticker`'s current run (the session after the first list of the
    unbroken run of lists, ending at the newest, naming it at the same sign) and whether it
    is a short; None when the newest list does not name it."""
    if not lists:
        return None
    newest = _named(lists[-1], ticker)
    if newest is None:
        return None
    short = newest.weight < 0
    first = lists[-1].list_date
    for old in reversed(lists[:-1]):
        same = _named(old, ticker)
        if same is None or (same.weight < 0) != short:
            break
        first = old.list_date
    return next_session(first), short


def _named(listing: PickList, ticker: str) -> Pick | None:
    return next((p for p in listing.picks if p.ticker == ticker and p.weight != 0), None)


def _terms(lists: Sequence[PickList], ticker: str, day: date) -> tuple[Pick, date] | None:
    """The pick in force at `day`'s close: from the latest list dated before `day`."""
    for listing in reversed(lists):
        if listing.list_date < day and (pick := _named(listing, ticker)) is not None:
            return pick, listing.list_date
    return None


def due_exits(
    lists: Sequence[PickList],
    last_close: date,
    closes: Mapping[str, Mapping[date, float]],
    splits: Mapping[str, Mapping[date, float]],
) -> dict[str, Due]:
    """The names of the newest list in `lists` (oldest first, every list known by the run)
    whose stated hold had elapsed, or whose checkable sell condition was met, at any session
    close from their entry through `last_close` (the latest close the run knows). `closes`
    and `splits` hold each name's raw closes and split ex-dates as known by the run."""
    if not lists:
        return {}
    days = [d for d in all_sessions() if d <= last_close]
    out: dict[str, Due] = {}
    for pick in lists[-1].picks:
        entry = entry_session(lists, pick.ticker)
        if entry is None or pick.ticker in out:
            continue
        start = entry[0]
        for day in (d for d in days if d >= start):
            due = _due_on(lists, pick.ticker, start, day, closes, splits)
            if due is not None:
                out[pick.ticker] = due
                break
    return out


def _due_on(
    lists: Sequence[PickList],
    ticker: str,
    entry: date,
    day: date,
    closes: Mapping[str, Mapping[date, float]],
    splits: Mapping[str, Mapping[date, float]],
) -> Due | None:
    found = _terms(lists, ticker, day)
    if found is None:
        return None
    pick, written = found
    hold = journal_exec.hold_days(pick.reason)
    held = journal_exec.sessions_held(entry, day)
    condition = journal_exec.parse_condition(journal_exec.sell_text(pick.reason), hold)
    if condition.checked:
        price_clause = condition.below is not None or condition.above is not None
        split_since = any(written < ex <= day for ex in splits.get(ticker, {}))
        close = closes.get(ticker, {}).get(day) if price_clause and not split_since else None
        if journal_exec.condition_state(condition, entry, day, close) == journal_exec.MET:
            price_met = close is not None and (
                (condition.below is not None and close < condition.below)
                or (condition.above is not None and close > condition.above)
            )
            if price_met:
                return Due(
                    ticker, SELL_CONDITION, day,
                    f"close {close:g} on {day} met '{condition.text}' (list {written})",
                )  # fmt: skip
            code = STATED_HOLD if condition.stated_time_exit else SELL_CONDITION
            return Due(
                ticker, code, day,
                f"{held} sessions held by {day} met '{condition.text}' (list {written})",
            )  # fmt: skip
    if hold is not None and held >= hold:
        return Due(
            ticker, STATED_HOLD, day, f"{held} sessions held by {day}, hold_days {hold}"
        )  # fmt: skip
    return None
