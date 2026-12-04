"""The store edge of the management journal (#3865): the daily snapshot `discovery nightly`
writes for each book. Reads the book's own fills, the stored bars, splits and SIC codes, all
as known at the snapshot time; writes one `snapshot` row. Rules and rows: `journal.py`."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable
from datetime import date, datetime, timedelta
from pathlib import Path

import duckdb
from pydantic import ValidationError

from tradepartner.calendar import all_sessions, last_completed_session, session_close
from tradepartner.config import Settings
from tradepartner.picks import guard, journal, journal_exec_cmd, reconcile
from tradepartner.picks.commands import (
    load_series,
    picks_dir,
    resolve_ids,
    store_facts,
    store_splits,
)
from tradepartner.picks.journal_risk import RISK, JournalConfig, book_risk, daily_returns, risk_body
from tradepartner.picks.ledger_cmd import sectors_of
from tradepartner.picks.record import RecordError
from tradepartner.picks.rules import PickList, PicksConfig


def _sessions_since(entry: date, session: date) -> int:
    """Sessions after the entry date up to the snapshot's session (0 on the entry day)."""
    days = all_sessions()
    return max(0, bisect_right(days, session) - bisect_right(days, entry))


def _start_equity(
    guard_rows: list[dict[str, object]], first_fill: datetime | None, at: datetime
) -> tuple[float | None, str]:
    """The account's equity before the book's first fill, from the guard's own equity
    readings (the first reading made before that fill; with no fill yet, the latest reading
    by `at`). `guard.GuardConfig.start_capital` stands in only when no reading qualifies."""
    readings = [
        (datetime.fromisoformat(str(r["at"])), float(str(r["equity"])))
        for r in guard_rows
        if r["type"] == "equity"
    ]
    if first_fill is None:
        known = [x for x in readings if x[0] <= at]
        return (known[-1][1], "latest guard equity reading") if known else (None, "")
    before = [x for x in readings if x[0] <= first_fill]
    if before:
        return before[0][1], "first guard equity reading before the first fill"
    capital = guard.GuardConfig().start_capital
    if capital is not None:
        return capital, "configured start capital"
    return None, "no equity reading before the first fill"


def write_snapshot(s: Settings, book: str, at: datetime) -> tuple[bool, str]:
    """Write the book's snapshot for the last completed session as of `at`, unless it is
    already there. Returns (written, a one-line description). Everything read is the state
    known at `at`: fills the book recorded by then, bars and splits with `known_at <= at`.
    Raises `RecordError` for a broken journal chain or fills store."""
    cfg = PicksConfig().select(book)
    directory = picks_dir(s, cfg)
    session = last_completed_session(at)
    key = f"snapshot:{book}:{session}"
    if any(r.get("key") == key for r in journal.rows(directory)):
        return False, f"{book}: snapshot for {session} already written"
    problem = reconcile.fills_file_problem(directory, book)
    if problem:
        raise RecordError(f"{book}: {problem}")
    sent = {x.client_order_id: x.symbol for x in reconcile.sent_orders(directory, book)}
    fills = journal.fill_rows(reconcile.recorded_fills(directory, book, at), sent)
    cutoff = min(at, session_close(session))  # a late rerun never counts the next session
    fills = [f for f in fills if f.filled_at <= cutoff]
    symbols = sorted({f.symbol for f in fills})
    splits = {
        sym: [(ex, r) for ex, r in found if math.isfinite(r) and r > 0]
        for sym, found in store_splits(s, symbols, at).items()
    }  # a stored split with a zero, negative or non-finite ratio is no split
    held = journal.holdings(fills, splits, session)
    guard_rows = guard.rows(directory, book)
    if not fills and not any(r["type"] == "equity" for r in guard_rows):
        return False, f"{book}: not started (no fills, no equity reading); no snapshot"
    start, basis = _start_equity(guard_rows, fills[0].filled_at if fills else None, cutoff)
    cash = None if start is None else journal.cash_from_fills(start, fills)
    marks: dict[str, tuple[date, float]] = {}
    stale: list[str] = []
    sectors: dict[str, str] = {}
    if held:
        if not Path(s.store.path).exists():
            raise RecordError(f"no store at {s.store.path}")
        with duckdb.connect(s.store.path, read_only=True) as conn:
            for sym in held:
                last, close, _ = store_facts(conn, [sym], at, 1)[sym]
                entered = held[sym].entry_at.astimezone(reconcile.NEW_YORK).date()
                if last is not None and close is not None and last < entered:
                    # never mark a position with a close from before its entry session
                    stale.append(f"{sym} (last close {last} is before its entry {entered})")
                elif last is not None and close is not None and last <= session:
                    # a split that went ex after the last bar: shares are already adjusted
                    gap = 1.0
                    for ex, ratio in splits.get(sym, ()):
                        if last < ex <= session:
                            gap *= ratio
                    marks[sym] = (last, close / gap)
            ids = {sym: (resolve_ids(conn, sym, session, at) or [""])[0] for sym in held}
            by_id = sectors_of(conn, [i for i in ids.values() if i], at)
            sectors = {sym: by_id[i] for sym, i in ids.items() if i in by_id}
    days = {
        sym: _sessions_since(h.entry_at.astimezone(reconcile.NEW_YORK).date(), session)
        for sym, h in held.items()
    }
    equity_rows = [
        r
        for r in guard_rows
        if r["type"] == "equity" and datetime.fromisoformat(str(r["at"])) <= cutoff
    ]
    last_eq = equity_rows[-1] if equity_rows else None
    body = journal.snapshot_body(
        book=book,
        session=session,
        at=at,
        held=held,
        marks=marks,
        sectors=sectors,
        days_held=days,
        cash=cash,
        broker_equity=float(str(last_eq["equity"])) if last_eq else None,
        broker_equity_at=str(last_eq["at"]) if last_eq else None,
        equity_note=(f"start equity: {basis}" if cash is not None else basis)
        + (f"; not marked, {', '.join(stale)}" if stale else ""),
    )
    wrote = journal.append_row(directory, body, key) is not None
    n = len(held)
    state = "written" if wrote else "already written"
    return wrote, f"{book}: snapshot {session} {state}, {n} name(s)"


def snapshot_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    """The nightly step: write the snapshot, return its line; raises on a damaged record and
    when the execution rows could not be recorded (#3940: a store busy at that moment is a
    failed step, never an ok line hiding the error)."""
    try:
        at = clock()
        line = write_snapshot(s, book, at)[1]
    except RecordError as err:
        raise RuntimeError(f"{book}: journal: {err}") from None
    # records only (#3887): shortfall, sell-condition and exit rows
    recorded, exec_line = journal_exec_cmd.execution_result(s, book, at)
    if not recorded:
        raise RuntimeError(f"{line}; {exec_line}")
    return f"{line}; {exec_line}"


def note_list_risk(
    s: Settings,
    cfg: PicksConfig,
    picks: PickList,
    now: datetime,
    out: Callable[[str], None] | None = None,
) -> bool:
    """Record the risk of a stored list at decision time (`risk_at_list`, keyed per book and
    list date, so a rerun adds nothing): each name's forecast daily volatility and the book's
    equal-weight versus risk split. Reads only bars known by `now` (the run's time) and
    sessions up to the list date. Never raises: a missing store or a thin history is a
    skipped name or no row, never a stopped run. A failure (a bad `JOURNAL_*` value, an
    unreadable store) is one warning line to `out`, never silent."""
    try:
        jcfg = JournalConfig()
        weights = {p.ticker: p.weight for p in picks.picks if p.weight != 0}
        if not weights or not Path(s.store.path).exists():
            return False
        since = picks.list_date - timedelta(days=jcfg.lookback_days)
        with duckdb.connect(s.store.path, read_only=True) as conn:
            market = load_series(
                conn,
                sorted(weights),
                since,
                now,
                resolve_on=dict.fromkeys(weights, picks.list_date),
            )
        returns: dict[str, dict[date, float]] = {}
        for sym in weights:
            closes = {d: c for d, c in market.closes.get(sym, {}).items() if d <= picks.list_date}
            returns[sym] = daily_returns(closes, market.splits.get(sym))
        body = risk_body(book_risk(weights, returns, jcfg), jcfg)
        return journal.note_record(
            picks_dir(s, cfg),
            RISK,
            cfg.book,
            now,
            f"risk:{cfg.book}:{picks.list_date}",
            {"list_date": picks.list_date.isoformat(), **body},
        )
    except Exception as err:  # records only
        if out is not None:
            if isinstance(err, ValidationError):  # a bad JOURNAL_* value: name the fields
                reason = "; ".join(
                    ("JOURNAL_" + str(e["loc"][0]).upper()) if e["loc"] else str(e["msg"])[:100]
                    for e in err.errors()
                )
            else:
                reason = (str(err).splitlines() or [""])[0][:160]
            out(
                f"  warning: the journal risk row was not recorded ({type(err).__name__}: {reason})"
            )
        return False
