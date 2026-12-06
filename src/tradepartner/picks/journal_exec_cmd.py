"""The store edge of the journal's execution and exit records (#3887), run by the nightly
journal step after the snapshot (`journal_cmd.snapshot_step`), never by the order path.

Three keyed, append-only row kinds (`journal.append_row`: the key check and the write
under the journal's one lock, so a rerun or an overlapping run adds nothing):

- `implementation_shortfall`, one per sent order, once its deadline (the session after
  the order's session) has closed and one more session has passed for its fills to be
  recorded. An order whose inputs stay missing past `JOURNAL_EXEC_RETRY_SESSIONS` is
  written as `unmeasured` with its reason, so no order is retried forever.
- `sell_condition_check`, one per held name per snapshot session: whether the pick's
  written sell condition was met at that session's close, using only bars known by the
  end of that session.
- `sell_condition_exit`, one per name that left the book between two snapshots: the
  intervention codes behind it, the condition's state at the decision close and its class.

Paper fills: Alpaca's paper broker models no impact, queue or price improvement; every row
says which account it measured.
"""

from __future__ import annotations

import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path

import duckdb

from tradepartner.calendar import (
    is_session,
    last_completed_session,
    next_session,
    previous_session,
    session_close,
    session_open,
)
from tradepartner.config import Settings
from tradepartner.picks import journal, journal_exec, reconcile, record
from tradepartner.picks.commands import load_series, picks_dir
from tradepartner.picks.journal_exec import Condition
from tradepartner.picks.journal_risk import JournalConfig
from tradepartner.picks.reconcile import NEW_YORK, RecordedFill, Sent
from tradepartner.picks.rules import PickList, PicksConfig
from tradepartner.store.db import open_read_only

PAPER_BASIS = "Alpaca paper fills: impact, queue and price improvement not modelled"
LIVE_BASIS = "broker fills and stored daily bars"


def _ok(x: float | None) -> float | None:
    """A usable price: finite and positive, else None."""
    return x if x is not None and math.isfinite(x) and x > 0 else None


def session_cutoff(session: date, at: datetime) -> datetime:
    """The latest `known_at` a fact may have to count for `session`: the end of that New
    York day (the evening's bar ingest included), never later than the run time `at`."""
    midnight = datetime.combine(session + timedelta(days=1), time.min, tzinfo=NEW_YORK)
    return min(at, midnight.astimezone(UTC))


def order_session(sent_at: datetime) -> tuple[date, bool]:
    """The session an order sent at `sent_at` works in, and whether it was sent after that
    session's open (a liquidation can be). An order sent after a close, or on a non-trading
    day, works in the next session."""
    day = sent_at.astimezone(NEW_YORK).date()
    if is_session(day) and sent_at < session_close(day):
        return day, sent_at > session_open(day)
    return next_session(day), False


@dataclass(frozen=True)
class _Ctx:
    """What one nightly pass reads once: the run time, the session, the book's records."""

    book: str
    at: datetime
    session: date
    account: str
    basis: str
    lists: tuple[PickList, ...]
    rows: tuple[dict[str, object], ...]
    keys: frozenset[str]
    sent: tuple[Sent, ...]
    fills: Mapping[str, Sequence[RecordedFill]]


def _written(
    ctx: _Ctx, symbol: str, cutoff: datetime, on: date
) -> tuple[str, int | None, date | None]:
    """The sell condition in force at `on`'s close for `symbol`: from the latest list known
    by `cutoff` and dated before `on` that names it. A list dated `on` is drawn from that
    close, so its condition applies from the next session (judging `on` by it would let a
    condition moved after the close hide a hit). Also the pick's `hold_days` on that list."""
    for listing in reversed(ctx.lists):
        if listing.known_at is None or listing.known_at > cutoff or listing.list_date >= on:
            continue
        for pick in listing.picks:
            if pick.ticker == symbol and pick.weight != 0:
                return (
                    journal_exec.sell_text(pick.reason),
                    journal_exec.hold_days(pick.reason),
                    listing.list_date,
                )
    return "", None, None


def _close_on(
    conn: duckdb.DuckDBPyConnection, symbol: str, basis: date, day: date, cutoff: datetime
) -> tuple[float | None, str]:
    """`symbol`'s raw close on `day` as known by `cutoff`, and a note when it cannot be
    used: missing or bad, or a split went ex after `basis` (the date of the list the
    condition was written on: its prices are on that day's share basis)."""
    market = load_series(conn, [symbol], basis, cutoff)
    if any(basis < ex <= day for ex in market.splits.get(symbol, {})):
        return None, "split since the condition was written; price clause not checked"
    close = _ok(market.closes.get(symbol, {}).get(day))
    return close, "" if close is not None else f"no usable close for {day} known by then"


def _state(
    conn: duckdb.DuckDBPyConnection,
    ctx: _Ctx,
    symbol: str,
    entry: date,
    day: date,
    cutoff: datetime,
) -> tuple[Condition, date | None, str, float | None, str]:
    """The written condition for `symbol` as known by `cutoff`, and its state at `day`'s
    close using only bars known by `cutoff`: (condition, its list date, state, close,
    note)."""
    text, hold, list_date = _written(ctx, symbol, cutoff, day)
    condition = journal_exec.parse_condition(text, hold)
    if not condition.checked:
        why = "no written sell condition" if not text else "not a checkable form"
        return condition, list_date, journal_exec.UNCHECKED, None, why
    close, note = (None, "")
    if condition.below is not None or condition.above is not None:
        close, note = _close_on(conn, symbol, list_date or entry, day, cutoff)
    return (
        condition,
        list_date,
        journal_exec.condition_state(condition, entry, day, close),
        (close),
        note,
    )


# ---- implementation shortfall ------------------------------------------------------------


def _shortfall_body(
    conn: duckdb.DuckDBPyConnection, ctx: _Ctx, order: Sent, final: bool
) -> tuple[dict[str, object] | None, str, bool]:
    """One order's shortfall fields, or (None, the reason, whether the reason is
    permanent). With `final`, a missing deadline close no longer waits: the row is
    written with the missed exposure unknown."""
    osess, after_open = order_session(order.at)
    deadline = next_session(osess)
    listing = next(
        (
            x
            for x in reversed(ctx.lists)
            if x.list_date < osess and x.known_at is not None and x.known_at <= order.at
        ),
        None,
    )
    if listing is None or listing.known_at is None:
        return None, "no list stored before the order", True
    if order.quantity is None and order.notional is None:
        # not permanent: `reconcile` may still store the broker's order size (retried until the
        # window ends, then recorded unmeasured)
        return None, "requested size not recorded at send", False
    sym = order.symbol
    decided = load_series(conn, [sym], listing.list_date, listing.known_at)
    decision = _ok(decided.closes.get(sym, {}).get(listing.list_date))
    if decision is None:
        return None, f"no usable {listing.list_date} close known at the list time", False
    market = load_series(conn, [sym], listing.list_date, ctx.at)
    splits = market.splits.get(sym, {})
    if any(listing.list_date < ex <= osess for ex in splits):
        return None, "a split went ex between the decision close and the open", True
    dividend = math.fsum(
        v
        for ex, v in market.dividends.get(sym, {}).items()
        if listing.list_date < ex <= deadline and math.isfinite(v)
    )
    opening = _ok(market.opens.get(sym, {}).get(osess))
    if opening is None:
        return None, f"no usable {osess} open", False
    close = _ok(market.closes.get(sym, {}).get(deadline))
    if close is not None:
        for ex, ratio in splits.items():
            if osess < ex <= deadline:
                if _ok(ratio) is None:
                    return None, "a bad split ratio before the deadline", True
                close *= ratio  # back to the order's share basis
    elif not final:
        return None, f"no usable {deadline} close yet", False
    mine = [
        f
        for f in ctx.fills.get(order.client_order_id, [])
        if f.filled_at <= session_close(deadline) and f.side == order.side.value
    ]
    filled = math.fsum(f.quantity for f in mine)
    avg = math.fsum(f.quantity * f.price for f in mine) / filled if filled > 0 else None
    last = max((f.filled_at for f in mine), default=None)
    intended = order.quantity if order.quantity is not None else order.notional / opening  # type: ignore[operator]
    part = journal_exec.shortfall(
        decision=decision,
        opening=opening,
        fill=avg,
        deadline_close=close,
        intended_quantity=intended,
        filled_quantity=filled,
        side=order.side.value,
        submit_at=order.at,
        fill_at=last,
        requested_notional=order.notional,
    )
    if part is None:
        return None, "invalid size, fill or price", True
    notes = []
    if close is None:
        notes.append("no deadline close; missed exposure unknown")
    if dividend:
        notes.append("a dividend went ex in the window: unadjusted, left out of the medians")
    if after_open:
        notes.append("sent after the open: the execution part runs from the open")
    body: dict[str, object] = {
        "status": "measured",
        "order_session": osess.isoformat(),
        "submitted_after_open": after_open,
        "decision_session": listing.list_date.isoformat(),
        "decision_list_known_at": listing.known_at.astimezone(UTC).isoformat(),
        "decision_relation": (
            "the list for this session"
            if next_session(listing.list_date) == osess
            else "the latest earlier list"
        ),
        "deadline_session": deadline.isoformat(),
        "dividend_in_window": round(dividend, 6),
        **part,
        "note": "; ".join(notes),
    }
    return body, "", False


def _shortfalls(
    conn: duckdb.DuckDBPyConnection, directory: Path, ctx: _Ctx, retry: int
) -> tuple[int, list[str]]:
    n, skipped = 0, []
    for order in ctx.sent:
        key = f"shortfall:{ctx.book}:{order.client_order_id}"
        if key in ctx.keys:
            continue
        osess, _ = order_session(order.at)
        deadline = next_session(osess)
        if next_session(deadline) > ctx.session:  # the deadline and one more session closed
            continue
        final = journal_exec.sessions_held(deadline, ctx.session) > retry
        body, why, permanent = _shortfall_body(conn, ctx, order, final)
        if body is None:
            if not (permanent or final):
                skipped.append(f"{order.client_order_id}: {why}")
                continue
            body = {"status": "unmeasured", "reason": why}
        row: dict[str, object] = {
            "row": journal_exec.SHORTFALL,
            "book": ctx.book,
            "account": ctx.account,
            "basis": ctx.basis,
            "known_at": ctx.at.astimezone(UTC).isoformat(),
            "order_id": order.client_order_id,
            "symbol": order.symbol,
            "side": order.side.value,
            **body,
        }
        n += journal.append_row(directory, row, key) is not None
    return n, skipped


# ---- sell conditions ---------------------------------------------------------------------


def _positions(snapshot: Mapping[str, object]) -> dict[str, tuple[float, date]]:
    """symbol -> (shares, entry date) of a snapshot row; a malformed position is left out."""
    out: dict[str, tuple[float, date]] = {}
    found = snapshot.get("positions")
    for p in found if isinstance(found, list) else []:
        try:
            shares = float(p["shares"])
            if math.isfinite(shares) and shares != 0:
                out[str(p["symbol"])] = (shares, date.fromisoformat(str(p["entry_date"])))
        except (KeyError, TypeError, ValueError):
            continue
    return out


def _checks(
    conn: duckdb.DuckDBPyConnection, directory: Path, ctx: _Ctx, snapshot: Mapping[str, object]
) -> int:
    n = 0
    cutoff = session_cutoff(ctx.session, ctx.at)
    for sym, (shares, entry) in sorted(_positions(snapshot).items()):
        key = f"condition:{ctx.book}:{ctx.session}:{sym}"
        if key in ctx.keys:
            continue
        condition, list_date, state, close, note = _state(
            conn, ctx, sym, entry, ctx.session, cutoff
        )
        row: dict[str, object] = {
            "row": journal_exec.CONDITION,
            "book": ctx.book,
            "account": ctx.account,
            "known_at": ctx.at.astimezone(UTC).isoformat(),
            "session": ctx.session.isoformat(),
            "symbol": sym,
            "direction": "long" if shares > 0 else "short",
            "entry_date": entry.isoformat(),
            "condition": condition.text,
            "condition_list_date": list_date.isoformat() if list_date else None,
            "state": state,
            # the desk's STATED time exit (`or at hold_days`), not the book's mechanical one
            "stated_time_exit_met": journal_exec.stated_time_exit_met(
                condition, entry, ctx.session
            ),
            "close": close,
            "facts_known_by": cutoff.isoformat(),
            "note": note,
        }
        n += journal.append_row(directory, row, key) is not None
    return n


def _exit_codes(
    ctx: _Ctx, symbol: str, after: date, through: date
) -> tuple[list[str], date | None]:
    """The intervention codes recorded for `symbol`'s exit in sessions (after, through],
    and the list date the plan's exit row names (None for a liquidation or guard)."""
    codes: list[str] = []
    list_date: date | None = None
    for r in ctx.rows:
        if r.get("row") != journal.INTERVENTION or r.get("symbol") != symbol:
            continue
        code = str(r.get("code", ""))
        if r.get("order_session") is not None:
            day = date.fromisoformat(str(r["order_session"]))
        else:
            day = datetime.fromisoformat(str(r["known_at"])).astimezone(NEW_YORK).date()
        if not (after < day <= through):
            continue
        codes.append(code)
        if r.get("list_date") is not None and r.get("order_session") is not None:
            list_date = date.fromisoformat(str(r["list_date"]))
    return codes, list_date


def _exits(
    conn: duckdb.DuckDBPyConnection,
    directory: Path,
    ctx: _Ctx,
    prior: Mapping[str, object],
    current: Mapping[str, object],
) -> int:
    n = 0
    before = date.fromisoformat(str(prior["session"]))
    now_held = _positions(current)
    for sym, (shares, entry) in sorted(_positions(prior).items()):
        still = now_held.get(sym)
        if still is not None and (still[0] > 0) == (shares > 0):
            continue
        closing = "sell" if shares > 0 else "buy"
        ids = {o.client_order_id for o in ctx.sent if o.symbol == sym}
        last = max(
            (
                f.filled_at
                for oid in ids
                for f in ctx.fills.get(oid, [])
                if f.side == closing
                and session_close(before) < f.filled_at <= session_close(ctx.session)
            ),
            default=None,
        )
        exit_session = last.astimezone(NEW_YORK).date() if last else ctx.session
        key = f"condition_exit:{ctx.book}:{exit_session}:{sym}"
        if key in ctx.keys:
            continue
        codes, list_date = _exit_codes(ctx, sym, before, exit_session)
        decided = next((x for x in ctx.lists if x.list_date == list_date), None)
        if decided is not None and decided.known_at is not None:
            day, cutoff = decided.list_date, decided.known_at  # the close the list was drawn from
        else:
            day = previous_session(exit_session)
            cutoff = session_cutoff(day, ctx.at)
        condition, cond_list, state, close, note = _state(conn, ctx, sym, entry, day, cutoff)
        notes = [x for x in (note, "" if last else "no closing fill found") if x]
        row: dict[str, object] = {
            "row": journal_exec.EXIT,
            "book": ctx.book,
            "account": ctx.account,
            "known_at": ctx.at.astimezone(UTC).isoformat(),
            "session": exit_session.isoformat(),
            "symbol": sym,
            "direction": "long" if shares > 0 else "short",
            "entry_date": entry.isoformat(),
            "condition": condition.text,
            "condition_list_date": cond_list.isoformat() if cond_list else None,
            "decision_session": day.isoformat(),
            "facts_known_by": cutoff.astimezone(UTC).isoformat(),
            "condition_state": state,
            "intervention_codes": codes,
            "exit_kind": journal_exec.exit_kind(codes, state),
            "close": close,
            "note": "; ".join(notes),
        }
        n += journal.append_row(directory, row, key) is not None
    return n


def write_execution_rows(
    s: Settings, book: str, at: datetime, jcfg: JournalConfig | None = None
) -> tuple[int, list[str]]:
    """Append the book's due shortfall rows and this session's condition and exit rows, all
    from facts known at `at`. Returns (rows written, named skips). Reads the book's records
    and the store (read-only); writes only journal rows. Raises on a broken record or an
    unreadable store: the caller turns that into one line."""
    jcfg = jcfg or JournalConfig()
    directory = picks_dir(s, PicksConfig().select(book))
    session = last_completed_session(at)
    rows = journal.rows(directory)
    paper = bool(s.alpaca.paper)
    ctx = _Ctx(
        book=book,
        at=at,
        session=session,
        account="paper" if paper else "live",
        basis=PAPER_BASIS if paper else LIVE_BASIS,
        lists=tuple(x for x in record.stored_lists(directory) if x.known_at and x.known_at <= at),
        rows=tuple(rows),
        keys=frozenset(str(r["key"]) for r in rows if "key" in r),
        sent=tuple(reconcile.sent_orders(directory, book, at)),
        fills=reconcile.recorded_fills(directory, book, at),
    )
    snaps = sorted(
        (r for r in rows if r.get("row") == journal.SNAPSHOT),
        key=lambda r: (str(r["session"]), str(r["known_at"])),
    )
    current = [r for r in snaps if r["session"] == session.isoformat()]
    prior = [r for r in snaps if str(r["session"]) < session.isoformat()]
    if not ctx.sent and not current:
        return 0, []
    if not Path(s.store.path).exists():
        return 0, [f"no store at {s.store.path}"]
    with open_read_only(s) as conn:
        n, skipped = _shortfalls(conn, directory, ctx, jcfg.exec_retry_sessions)
        if current:
            n += _checks(conn, directory, ctx, current[0])
            if prior:
                n += _exits(conn, directory, ctx, prior[-1], current[0])
    return n, skipped


def execution_result(s: Settings, book: str, at: datetime) -> tuple[bool, str]:
    """`write_execution_rows` as (recorded, one line for the nightly output). Never raises:
    these are records only, so a failure is (False, a line naming it); the nightly's journal
    step then reports FAILED rather than ok (#3940), and a rerun writes what is missing."""
    try:
        n, skipped = write_execution_rows(s, book, at)
    except Exception as err:  # records only
        reason = (str(err).splitlines() or [""])[0][:160]
        return False, f"execution rows not recorded ({type(err).__name__}: {reason})"
    more = f" ({'; '.join(skipped[:5])}{'; ...' if len(skipped) > 5 else ''})" if skipped else ""
    return True, f"execution rows {n}, waiting {len(skipped)}{more}"


def execution_line(s: Settings, book: str, at: datetime) -> str:
    """`execution_result`'s line alone. Never raises."""
    return execution_result(s, book, at)[1]
