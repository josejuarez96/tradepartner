"""The EDGAR clock rule and the conservative read time of a clock-suspect filing (#3864).

`clock_suspect` (#1358, "The clock") flags a filing whose acceptance stamp fits only a
moved clock, given its filing date. Stored `known_at` equals `accepted_at`, so for a
suspect row that instant can precede the moment the filing was public. The readers of
the ownership tables apply `effective_known_at` instead, so a stored row is never
rewritten. Pure functions, no I/O; `health` and the EDGAR adapter import from here.
"""

from __future__ import annotations

from datetime import UTC, date, datetime, time
from zoneinfo import ZoneInfo

from tradepartner.calendar import is_session, next_session
from tradepartner.timeutil import ensure_tz_aware_utc

#: EDGAR's filing-date rule: a submission accepted on a business day after
#: 17:30 New York is dated the next business day, one before it that day
#: (#1358, "The clock"; T164's count found the cutoff holds for 8-Ks). A
#: rule of the source, not a tunable threshold.
EDGAR_FILING_DATE_CUTOFF = time(17, 30)
#: The last moment EDGAR accepts a filing carrying the same day's filing date.
EDGAR_LAST_ACCEPTANCE = time(22, 0)
_NEW_YORK = ZoneInfo("America/New_York")


def clock_suspect(accepted_at: datetime, filed: date) -> bool:
    """The clock detector (#1358, "The clock"): whether a stamp fits only a
    moved clock, given the submissions payload's filing date. Early: accepted
    on a session before `EDGAR_FILING_DATE_CUTOFF` New York and dated a later
    day. Late: accepted on a New York date after its filing date. A health
    finding, never a repair; it catches only the moves that cross the
    filing-date rule."""
    local = ensure_tz_aware_utc(accepted_at, field_name="accepted_at").astimezone(_NEW_YORK)
    day = local.date()
    if day > filed:
        return True
    return is_session(day) and local.time() < EDGAR_FILING_DATE_CUTOFF and filed > day


def effective_known_at(accepted_at: datetime, filed: date) -> datetime:
    """When a filing's reads may first see it: `accepted_at`, and for a clock-suspect
    stamp the later of `accepted_at` and `EDGAR_LAST_ACCEPTANCE` (22:00 New York) on the
    filing date, the last moment EDGAR accepts a filing dated that day (the next
    session's when the filing date is not a session). The official close would be too
    early: a filing dated that day can be accepted after it (quant-auditor, #3864)."""
    accepted = ensure_tz_aware_utc(accepted_at, field_name="accepted_at")
    try:
        suspect = clock_suspect(accepted, filed)
    except ValueError:  # a date outside the calendar: only the calendar-free late rule applies
        suspect = accepted.astimezone(_NEW_YORK).date() > filed
    if not suspect:
        return accepted
    try:
        day = filed if is_session(filed) else next_session(filed)
    except ValueError:
        day = filed
    last = datetime.combine(day, EDGAR_LAST_ACCEPTANCE, tzinfo=_NEW_YORK).astimezone(UTC)
    return max(accepted, last)
