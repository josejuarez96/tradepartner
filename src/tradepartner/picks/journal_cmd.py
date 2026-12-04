"""The store edge of the management journal (#3865): the daily snapshot `discovery nightly`
writes for each book. Reads the book's own fills, the stored bars, splits and SIC codes, all
as known at the snapshot time; writes one `snapshot` row. Rules and rows: `journal.py`."""

from __future__ import annotations

import math
from bisect import bisect_right
from collections.abc import Callable, Sequence
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import duckdb

from tradepartner.calendar import all_sessions, last_completed_session, next_session, session_close
from tradepartner.config import Settings
from tradepartner.picks import guard, journal, journal_exec, reconcile, record
from tradepartner.picks.commands import (
    load_series,
    picks_dir,
    resolve_ids,
    store_facts,
    store_splits,
)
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
    splits = store_splits(s, symbols, at)
    held = journal.holdings(fills, splits, session)
    guard_rows = guard.rows(directory, book)
    if not fills and not any(r["type"] == "equity" for r in guard_rows):
        return False, f"{book}: not started (no fills, no equity reading); no snapshot"
    start, basis = _start_equity(guard_rows, fills[0].filled_at if fills else None, cutoff)
    cash = None if start is None else journal.cash_from_fills(start, fills)
    marks: dict[str, tuple[date, float]] = {}
    sectors: dict[str, str] = {}
    if held:
        if not Path(s.store.path).exists():
            raise RecordError(f"no store at {s.store.path}")
        with duckdb.connect(s.store.path, read_only=True) as conn:
            for sym in held:
                last, close, _ = store_facts(conn, [sym], at, 1)[sym]
                if last is not None and close is not None and last <= session:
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
        equity_note=f"start equity: {basis}" if cash is not None else basis,
    )
    wrote = journal.append_row(directory, body, key) is not None
    n = len(held)
    state = "written" if wrote else "already written"
    return wrote, f"{book}: snapshot {session} {state}, {n} name(s)"


def snapshot_step(s: Settings, clock: Callable[[], datetime], book: str) -> str:
    """The nightly step: write the snapshot, return its line; raises on a damaged record."""
    try:
        at = clock()
        line = write_snapshot(s, book, at)[1]
        count, skipped = write_execution_rows(s, book, at)
        detail = f" ({'; '.join(skipped[:5])})" if skipped else ""
        return f"{line}; execution/condition rows {count}, skipped {len(skipped)}{detail}"
    except RecordError as err:
        raise RuntimeError(f"{book}: journal: {err}") from None


def _valid_price(value: float | None) -> float | None:
    return value if value is not None and math.isfinite(value) and value > 0 else None


def _session_cutoff(session: date, at: datetime) -> datetime:
    """Latest fact time allowed for a session, including that evening's close ingest."""
    local_midnight = datetime.combine(
        session + timedelta(days=1), time.min, tzinfo=reconcile.NEW_YORK
    )
    return min(at, local_midnight.astimezone(UTC))


def _reason_for(lists: Sequence[PickList], symbol: str, entry: date) -> str:
    eligible = [x for x in lists if x.list_date < entry]
    for listing in reversed(eligible):
        for pick in listing.picks:
            if pick.ticker == symbol:
                return str(pick.reason)
    return ""


def write_execution_rows(s: Settings, book: str, at: datetime) -> tuple[int, list[str]]:
    """Append matured order shortfalls and this session's held-position checks.

    Returns (rows written, named skips for missing or bad inputs). All facts are read as
    known at `at`; a row is keyed under the journal's existing lock.
    """
    directory = picks_dir(s, PicksConfig().select(book))
    session = last_completed_session(at)
    rows = journal.rows(directory)
    snapshots = [
        r
        for r in rows
        if r.get("row") == journal.SNAPSHOT and r.get("session") == session.isoformat()
    ]
    sent = reconcile.sent_orders(directory, book)
    fills = reconcile.recorded_fills(directory, book, at)
    listings = record.stored_lists(directory)
    if not Path(s.store.path).exists():
        return 0, ["store unavailable"]
    n = 0
    skipped: list[str] = []
    with duckdb.connect(s.store.path, read_only=True) as conn:
        for order in sent:
            order_session = order.at.astimezone(reconcile.NEW_YORK).date()
            # The order is submitted before its session's open; the fixed measurement
            # deadline is the following trading session's close.
            if order_session >= session or next_session(order_session) > session:
                continue
            key = f"shortfall:{book}:{order.client_order_id}"
            if any(r.get("key") == key for r in rows):
                continue
            listing = next((x for x in reversed(listings) if x.list_date < order_session), None)
            if listing is None:
                skipped.append(f"{order.client_order_id}: no prior list")
                continue
            symbol = order.symbol
            deadline = next_session(order_session)
            series = load_series(conn, [symbol], listing.list_date, at)
            if listing.known_at is None:
                skipped.append(f"{order.client_order_id}: list time missing")
                continue
            decision_series = load_series(conn, [symbol], listing.list_date, listing.known_at)
            decision = _valid_price(decision_series.closes.get(symbol, {}).get(listing.list_date))
            opening = _valid_price(series.opens.get(symbol, {}).get(order_session))
            close = _valid_price(series.closes.get(symbol, {}).get(deadline))
            if decision is None or opening is None:
                skipped.append(f"{order.client_order_id}: decision close or open missing/nonfinite")
                continue
            qty = (
                order.quantity
                if order.quantity is not None
                else (order.notional / opening if order.notional is not None else None)
            )
            if qty is None:
                skipped.append(f"{order.client_order_id}: intended size unavailable")
                continue
            known_fills = [
                f
                for f in fills.get(order.client_order_id, [])
                if f.filled_at <= session_close(deadline) and f.known_at <= at
            ]
            filled = sum(f.quantity for f in known_fills)
            avg = sum(f.quantity * f.price for f in known_fills) / filled if filled > 0 else None
            latest = max((f.filled_at for f in known_fills), default=None)
            part = journal_exec.shortfall(
                decision,
                opening,
                avg,
                close,
                qty,
                filled,
                order.side.value,
                order.at,
                latest,
                order.notional,
            )
            if part is None:
                skipped.append(f"{order.client_order_id}: fill or size invalid")
                continue
            body: dict[str, object] = {
                "row": journal_exec.SHORTFALL,
                "book": book,
                "known_at": at.astimezone(UTC).isoformat(),
                "order_id": order.client_order_id,
                "symbol": symbol,
                "side": order.side.value,
                "decision_session": listing.list_date.isoformat(),
                "decision_relation": (
                    "list_order"
                    if next_session(listing.list_date) == order_session
                    else "latest_prior_list"
                ),
                "deadline_session": deadline.isoformat(),
                "account": "paper" if s.alpaca.paper else "live",
                "basis": "Alpaca paper: impact, queue and price improvement unmodelled"
                if s.alpaca.paper
                else "observed fills and daily bars",
                "note": "missing deadline close; missed exposure unavailable"
                if close is None
                else "",
                **part,
            }
            n += journal.append_row(directory, body, key) is not None
        if snapshots:
            snap = snapshots[-1]
            positions = [p for p in snap.get("positions", []) if isinstance(p, dict)]  # type: ignore[attr-defined]
            for position in positions:
                symbol = str(position["symbol"])
                key = f"condition:{book}:{session}:{symbol}"
                if any(r.get("key") == key for r in rows):
                    continue
                entry = date.fromisoformat(str(position["entry_date"]))
                reason = _reason_for(listings, symbol, entry)
                condition = journal_exec.parse_condition(reason)
                series = load_series(conn, [symbol], entry, _session_cutoff(session, at))
                close = _valid_price(series.closes.get(symbol, {}).get(session))
                split = any(entry < ex <= session for ex in series.splits.get(symbol, {}))
                state = journal_exec.condition_state(
                    condition,
                    session,
                    entry,
                    None if split else close,
                    session if close is not None and not split else None,
                )
                body = {
                    "row": journal_exec.CONDITION,
                    "book": book,
                    "account": "paper" if s.alpaca.paper else "live",
                    "known_at": at.astimezone(UTC).isoformat(),
                    "session": session.isoformat(),
                    "symbol": symbol,
                    "entry_date": entry.isoformat(),
                    "condition": condition.text,
                    "state": state,
                    "close": close,
                    "note": (
                        "split since entry; price clause unavailable"
                        if split
                        else "missing session close"
                        if close is None
                        else ""
                    ),
                }
                n += journal.append_row(directory, body, key) is not None
            # A vanished holding is an actual exit only when the current snapshot exists.
            earlier = [
                r
                for r in rows
                if r.get("row") == journal.SNAPSHOT and str(r.get("session")) < session.isoformat()
            ]
            if earlier:
                prior = earlier[-1]
                current = {str(p["symbol"]) for p in positions}
                for old in prior.get("positions", []):  # type: ignore[attr-defined]
                    symbol = str(old["symbol"])
                    if symbol in current:
                        continue
                    closing_side = "sell" if float(str(old["shares"])) > 0 else "buy"
                    closing_fills = [
                        f
                        for order in sent
                        if order.symbol == symbol
                        for f in fills.get(order.client_order_id, [])
                        if f.side == closing_side
                        and session_close(date.fromisoformat(str(prior["session"])))
                        < f.filled_at
                        <= session_close(session)
                    ]
                    last_fill = max((f.filled_at for f in closing_fills), default=None)
                    exit_session = (
                        last_fill.astimezone(reconcile.NEW_YORK).date() if last_fill else session
                    )
                    key = f"condition_exit:{book}:{exit_session}:{symbol}"
                    if any(r.get("key") == key for r in rows):
                        continue
                    entry = date.fromisoformat(str(old["entry_date"]))
                    condition = journal_exec.parse_condition(_reason_for(listings, symbol, entry))
                    series = load_series(conn, [symbol], entry, _session_cutoff(exit_session, at))
                    close = _valid_price(series.closes.get(symbol, {}).get(exit_session))
                    split = any(entry < ex <= exit_session for ex in series.splits.get(symbol, {}))
                    state = (
                        journal_exec.condition_state(
                            condition,
                            exit_session,
                            entry,
                            None if split else close,
                            exit_session if close is not None and not split else None,
                        )
                        if last_fill is not None
                        else "unknown"
                    )
                    codes = [
                        str(r.get("code"))
                        for r in rows
                        if r.get("row") == journal.INTERVENTION
                        and r.get("symbol") == symbol
                        and (
                            str(prior["session"])
                            < str(r.get("order_session", ""))
                            <= exit_session.isoformat()
                            or (
                                str(r.get("code")) == journal.LIQUIDATION
                                and str(prior["known_at"])
                                < str(r.get("known_at", ""))
                                <= at.isoformat()
                            )
                        )
                    ]
                    body = {
                        "row": journal_exec.EXIT,
                        "book": book,
                        "account": "paper" if s.alpaca.paper else "live",
                        "known_at": at.astimezone(UTC).isoformat(),
                        "session": exit_session.isoformat(),
                        "symbol": symbol,
                        "condition": condition.text,
                        "condition_state": state,
                        "exit_kind": journal_exec.exit_kind(codes, state),
                        "intervention_codes": codes,
                        "note": (
                            "closing fill unavailable"
                            if last_fill is None
                            else "split since entry; price clause unavailable"
                            if split
                            else "missing exit close"
                            if close is None
                            else ""
                        ),
                    }
                    n += journal.append_row(directory, body, key) is not None
    return n, skipped
