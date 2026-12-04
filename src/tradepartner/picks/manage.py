"""`tradepartner picks manage --book <b>`: the exits-only run (#3941). No list is read or
stored. It closes only the held names that are due on their own: past the profile's hold
limit (`aged_out`), past the pick's stated `hold_days`, or at its checkable sell condition
(`stated_exit`). It never buys, never trims and never opens. A name the newest stored list
does not name is left alone (the run that stored that list already sold it). Dry run by
default, like `picks run`; the same guard, run lock and order path, and the same client
order ids as a `picks run` for that session, so the two can never send one exit twice. Safe
to schedule daily: with nothing due it sends nothing."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime
from pathlib import Path

import duckdb

from tradepartner.adapters.broker import Broker, OrderRequest, PositionIntent, Side
from tradepartner.calendar import last_completed_session, next_session, session_open
from tradepartner.config import Settings
from tradepartner.picks import journal, record
from tradepartner.picks.commands import (
    BrokerFactory,
    _known,
    guarded_run,
    picks_dir,
    send_orders,
    stated_exits,
)
from tradepartner.picks.rules import (
    PicksConfig,
    PlannedOrder,
    Refused,
    account_guard,
    aged_out,
    client_order_id,
)
from tradepartner.store.journal import open_window

MANAGED = "picks manage"


def manage_book(
    dry_run: bool,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
    book: str,
) -> None:
    """Close (or with dry_run only print) the held names of `book` that are due on their own
    terms, under the same guard as `picks run`."""

    now = clock()
    session = next_session(last_completed_session(now))
    if now >= session_open(session):
        # a late scheduled run is a plain refusal before the guard: it never stops the book
        raise Refused(f"refused: session {session} has opened; exits go before the open")

    def body(b: Broker, cfg: PicksConfig, run_id: str) -> None:
        _manage(dry_run, settings(), clock, b, out, cfg, run_id)

    guarded_run(body, dry_run, settings=settings, clock=clock, broker=broker, out=out, book=book)


def _manage(
    dry_run: bool,
    s: Settings,
    clock: Callable[[], datetime],
    b: Broker,
    out: Callable[[str], None],
    cfg: PicksConfig,
    run_id: str,
) -> None:
    now = clock()
    prof = cfg.profile
    directory = picks_dir(s, cfg)
    last_close = last_completed_session(now)
    session = next_session(last_close)
    opens_at = session_open(session)
    if now >= opens_at:
        raise Refused(f"refused: session {session} has opened; exits go before the open")
    if not Path(s.store.path).exists():
        raise Refused(f"refused: no store at {s.store.path}")
    lists = [x for x in _known(record.stored_lists(directory), now) if x.list_date <= last_close]
    positions = {sym: p.quantity for sym, p in b.positions().items() if p.quantity != 0}
    with duckdb.connect(s.store.path, read_only=True) as conn:
        window_open = open_window(conn, cfg.book_id) is not None
        due = stated_exits(conn, lists, last_close, now) if lists else {}
    problems = account_guard(
        strategy_window_open=window_open,
        positions=positions,
        opened_by_picks=record.opened_tickers(directory, cfg.book_id),
    )
    if problems:
        raise Refused(*[f"refused: {line}" for line in problems])
    aged = aged_out(lists, lists[-1], session, prof.max_hold_sessions) if lists else set()
    newest = {p.ticker: p.weight for p in lists[-1].picks if p.weight != 0} if lists else {}
    orders: list[PlannedOrder] = []
    codes: dict[str, str] = {}
    mode = "DRY RUN" if dry_run else "SENDING"
    out(f"{mode}: book {cfg.book}, exits only, orders for session {session}")
    for sym, qty in sorted(positions.items()):
        if sym not in newest or (newest[sym] < 0) != (qty < 0):
            out(f"  {sym}: held, not on the newest list at this sign; left to `picks run`")
            continue
        if sym in due:
            codes[sym] = due[sym].code
            out(f"  {sym}: {due[sym].code} ({due[sym].detail})")
        elif sym in aged:
            codes[sym] = journal.AGED_OUT
            out(f"  {sym}: held {prof.max_hold_sessions} sessions (profile limit)")
        else:
            continue
        side = Side.SELL if qty > 0 else Side.BUY
        intent = PositionIntent.SELL_TO_CLOSE if qty > 0 else PositionIntent.BUY_TO_CLOSE
        oid = client_order_id(cfg.book_id, session, sym, side)
        note = "sell" if qty > 0 else "cover"
        orders.append(PlannedOrder(OrderRequest(oid, sym, side, quantity=abs(qty),
                                                position_intent=intent), note))  # fmt: skip
    if not orders:
        out("  nothing due")
        return
    if not dry_run:
        for o in orders:
            sym = o.request.symbol
            key = f"exit:{cfg.book}:{session}:{sym}:{codes[sym]}"
            journal.note(
                directory, cfg.book, codes[sym], now, key,
                symbol=sym, order_session=session.isoformat(), order=o.note, source=MANAGED,
            )  # fmt: skip
    lines = send_orders(
        b,
        orders,
        directory,
        now,
        cfg.book_id,
        dry_run=dry_run,
        positions=positions,
        max_orders=len(orders),  # shrinking risk is never capped by the per-run limit
        quantity_decimals=s.alpaca.quantity_decimals or 0,
        allow_short=True,  # only closes are sent: sell_to_close and buy_to_close
        clock=clock,
        stop_at=opens_at,
        book=cfg.book,
        run_id=None if dry_run else run_id,
    )
    for line in lines:
        out(line)
