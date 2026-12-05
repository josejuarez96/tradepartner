"""When maintenance may start a batch (data-processing v2 spec req 8, #4042).

Between batches `maintain` holds no connection. It starts the next batch only when
`now` is outside every quiet interval (`backtest.quiet`: `lab.quiet_intervals`, whose
default covers the 18:30 ET ingest, plus the paper interval, so the lab and maintenance
share one definition) and no live process is waiting on the store (`waiters`, the pids
`store.db.live_waiters` returns). Pure: the clock is `now`, the waiters are an argument,
and the only I/O-shaped input, the XNYS session open, is a caller-replaceable function.
"""

from __future__ import annotations

from collections.abc import Collection
from datetime import date, datetime

from tradepartner import calendar
from tradepartner.backtest import quiet
from tradepartner.config import Settings

__all__ = ["may_start_batch"]


def _session_open(day: date) -> datetime | None:
    return calendar.session_open(day) if calendar.is_session(day) else None


def may_start_batch(
    now: datetime,
    settings: Settings,
    waiters: Collection[int],
    *,
    session_open: quiet.SessionOpen = _session_open,
) -> bool:
    """True when a maintenance batch may start at `now` (tz-aware).

    False with any waiter, and inside a configured quiet interval or the paper
    interval. The paper interval is always assumed open, so the check errs towards
    yielding on a day the paper run turns out to have nothing to do. Raises
    `ValueError` on a naive `now` or a malformed `lab.quiet_intervals`, never silently
    allowing a start.
    """
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError(f"now must be tz-aware, got naive {now!r}")
    if waiters:
        return False
    return not quiet.in_quiet_interval(
        now, settings, paper_window_open=True, session_open=session_open
    )
