"""`tradepartner picks run|report`: the I/O edge of the pick book. Dry run by default."""

from __future__ import annotations

import contextlib
import statistics
from collections.abc import Callable, Iterator, Mapping
from dataclasses import dataclass
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from tradepartner.adapters.alpaca_prices import alpaca_symbol
from tradepartner.adapters.broker import (
    Broker,
    OrderRequest,
    OrderStatus,
    UnknownOrderError,
)
from tradepartner.calendar import next_session, previous_session, session_close, session_open
from tradepartner.config import RiskConfig, Settings
from tradepartner.discovery import screens
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.execution.wrapper import SuppliedOrderError, submit_supplied_orders
from tradepartner.picks import guard, journal, reconcile, record, stated_exit
from tradepartner.picks.rules import (
    Facts,
    LedgerRefused,
    PickList,
    PicksConfig,
    PlannedOrder,
    Refused,
    account_guard,
    aged_out,
    effective_targets,
    parse_pick_file,
    plan_orders,
    validate,
)
from tradepartner.picks.score import (
    Market,
    Rebalance,
    Scored,
    beta,
    daily_returns,
    draw_paths,
    max_drawdown,
    percentile,
    simulate,
)
from tradepartner.store.asof import borrow_status_as_of, live_actions_as_of
from tradepartner.store.db import StoreLockedError, StoreSameProcessLockedError, open_read_only
from tradepartner.store.journal import open_window
from tradepartner.universe import _assets_snapshot_known

BrokerFactory = Callable[[Settings, Callable[[], datetime], str], Broker]


def picks_dir(s: Settings, cfg: PicksConfig) -> Path:
    """The selected book's records directory: `data_dir` (and the book's own `subdir`) under
    the store's folder unless it is absolute. Books never share one."""
    return Path(s.store.path).parent / cfg.data_dir / cfg.profile.subdir


def _fail(message: str) -> Refused:
    return Refused(message)


class StoreBusy(Refused):
    """Another process held the store's write lock for the whole `store.lock_retry_seconds`
    wait (#3939). Nothing was sent; the book is not known to be wrong, so the kill switch is
    left as it was and the next run tries again."""


@contextlib.contextmanager
def read_store(s: Settings) -> Iterator[duckdb.DuckDBPyConnection]:
    """One short read-only store connection that waits for another process's write lock for
    up to `store.lock_retry_seconds` (the write path's backoff), then raises `StoreBusy`. A
    same-process mode clash is a bug and propagates as it is."""
    with contextlib.ExitStack() as stack:
        try:
            conn = stack.enter_context(open_read_only(s, retry=True))
        except StoreSameProcessLockedError:
            raise
        except StoreLockedError as err:
            raise StoreBusy(
                f"refused: the store is busy: another process held its write lock for "
                f"{s.store.lock_retry_seconds}s ({s.store.path})",
                "nothing submitted; the kill switch is unchanged; the next run tries again",
            ) from err
        yield conn


@contextlib.contextmanager
def _refusing_missing_paper_keys() -> Iterator[None]:
    """Turn a broker build with no usable paper key pair into one refusal line: the adapter's
    own text (variables and cause, never a value, by its contract), no traceback. The error
    is matched by name because the execution boundary keeps this module from importing the
    trading adapter (ADR 0003); that name is pinned in the test that drives `build_broker`."""
    try:
        yield
    except Exception as err:
        if type(err).__name__ != "AlpacaPaperCredentialsError":
            raise
        raise Refused(f"refused: {err}; nothing submitted") from None


def resolve_ids(conn: duckdb.DuckDBPyConnection, ticker: str, on: date, now: datetime) -> list[str]:
    """The security that carried `ticker` on `on`: the listing with the latest `valid_from`
    at or before it, known by `now`. A reused ticker never resolves to a later issuer."""
    rows = conn.execute(
        "SELECT security_id FROM listings WHERE ticker = ? AND valid_from <= ? AND known_at <= ? "
        "ORDER BY valid_from DESC, known_at DESC LIMIT 1",
        [ticker, on, now],
    ).fetchall()
    return [r[0] for r in rows]


def _bars(
    conn: duckdb.DuckDBPyConnection, ticker: str, now: datetime, window: int
) -> list[tuple[date, float, float]]:
    """(session, close, volume) of the latest `window` bars of the listing with the newest
    bar, read as of `now` only (no look-ahead)."""
    best: list[tuple[date, float, float]] = []
    for sid in resolve_ids(conn, ticker, now.date(), now):
        rows = conn.execute(
            "SELECT session, close, volume FROM prices_daily WHERE security_id = ? "
            "AND known_at <= ? QUALIFY row_number() OVER "
            "(PARTITION BY session ORDER BY known_at DESC) = 1 ORDER BY session DESC LIMIT ?",
            [sid, now, window],
        ).fetchall()
        if rows and (not best or rows[0][0] > best[0][0]):
            best = rows
    return best


def store_facts(
    conn: duckdb.DuckDBPyConnection, tickers: list[str], now: datetime, window: int
) -> dict[str, tuple[date | None, float | None, float | None]]:
    """Per ticker: last session, last close, median dollar volume."""
    out: dict[str, tuple[date | None, float | None, float | None]] = {}
    for t in tickers:
        bars = _bars(conn, t, now, window)
        if not bars:
            out[t] = (None, None, None)
            continue
        dv = statistics.median(c * v for _, c, v in bars)
        out[t] = (bars[0][0], bars[0][1], dv)
    return out


def shortable_symbols(conn: duckdb.DuckDBPyConnection, at: datetime) -> set[str] | None:
    """Alpaca symbols the store's assets snapshot marks active, shortable and easy to borrow
    as known at `at` (None when the store has no snapshot by then)."""
    if not _assets_snapshot_known(conn, at):
        return None
    frame = borrow_status_as_of(conn, at)
    keys = (
        alpaca_symbol(sym)
        for sym, status, short, easy in frame.select(
            "symbol", "status", "shortable", "easy_to_borrow"
        ).iter_rows()
        if short and easy and status == "active"
    )
    return {k for k in keys if k is not None}


def store_shortable(
    conn: duckdb.DuckDBPyConnection, tickers: list[str], now: datetime
) -> dict[str, bool | None]:
    """Per ticker: True when the store's assets snapshot as of `now` marks it shortable and
    easy to borrow, False when it does not, None when the store has no snapshot or no row."""
    if not _assets_snapshot_known(conn, now):
        return dict.fromkeys(tickers)
    wanted = sorted({k for t in tickers if (k := alpaca_symbol(t)) is not None})
    frame = borrow_status_as_of(conn, now, wanted)
    rows = {
        r["symbol"]: bool(r["shortable"] and r["easy_to_borrow"] and r["status"] == "active")
        for r in frame.iter_rows(named=True)
    }
    return {t: rows.get(alpaca_symbol(t)) for t in tickers}


def store_sectors(
    conn: duckdb.DuckDBPyConnection, tickers: list[str], now: datetime
) -> dict[str, str | None]:
    """Per ticker: its SIC major group (the first two digits of the latest classification
    known by `now`), or None where the store holds no SIC code (an ETF, say)."""
    out: dict[str, str | None] = {}
    for t in tickers:
        out[t] = None
        for sid in resolve_ids(conn, t, now.date(), now):
            row = conn.execute(
                "SELECT sic FROM classifications WHERE security_id = ? AND known_at <= ? "
                "AND sic IS NOT NULL ORDER BY known_at DESC LIMIT 1",
                [sid, now],
            ).fetchone()
            if row:
                out[t] = f"{int(row[0]):04d}"[:2]
    return out


def run_picks(
    file: Path,
    dry_run: bool,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
    book: str = "slow",
) -> None:
    """Validate the list, store it, and send (or with dry_run only print) the orders of the
    pick book `book`. Holds its account's run lock, so `paper start` and a second run
    cannot race it. The guard comes first: an engaged kill switch, a loss trigger or a
    reconciliation break refuses the run (a hard loss liquidates instead); a failed or
    refused real run engages the switch."""

    def body(b: Broker, cfg: PicksConfig, run_id: str) -> None:
        _run(file, dry_run, settings, clock, b, out, cfg, run_id)

    guarded_run(body, dry_run, settings=settings, clock=clock, broker=broker, out=out, book=book)


def guarded_run(
    body: Callable[[Broker, PicksConfig, str], None],
    dry_run: bool,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
    book: str = "slow",
) -> None:
    """Run `body` (given the broker, the book's config and the run id) under the book's run
    lock, after the guard, between `run_start` and `run_end` rows: what `picks run` and
    `picks manage` share. A refused or failed real body engages the switch."""
    cfg = PicksConfig().select(book)
    s = settings()
    directory = picks_dir(s, cfg)
    journaled = False  # a refusal gets exactly one journal row, from the nearest handler
    try:
        with run_lock(s, cfg.book_id):
            with _refusing_missing_paper_keys():
                b = broker(s, clock, cfg.book_id)
            try:
                if _gate(s, directory, cfg, b, clock(), dry_run, out):
                    return
            except Refused as err:  # a busy store included: refused, the switch unchanged
                if not dry_run:
                    journaled = True
                    journal.note(
                        directory, book, _refusal_code(err, journal.REFUSED_GATE), clock(),
                        lines=journal.clip(err.lines),
                    )  # fmt: skip
                raise
            except Exception as err:
                # a failed liquidation keeps its hard_loss cause; it is retried next run
                if not guard.derive(guard.rows(directory, book), guard.GuardConfig()).engaged:
                    _engage_failed(
                        directory, book, clock(), dry_run, f"guard check failed: {err}", alert_to=s
                    )
                raise
            run_id = f"{book}-{clock().astimezone(UTC):%Y%m%dT%H%M%S%f}"
            if not dry_run:
                guard.append(directory, book, "run_start", clock(), run_id=run_id)
                if guard.engaged_apart_from(guard.rows(directory, book), run_id):
                    # a stop landed between the gate and the start
                    guard.append(directory, book, "run_end", clock(), outcome="failed")
                    raise Refused("kill switch engaged; nothing submitted")
            try:
                body(b, cfg, run_id)
            except Exception as err:
                if not dry_run:
                    if isinstance(err, Refused):
                        journaled = True
                        journal.note(
                            directory, book, _refusal_code(err, journal.REFUSED_LIST), clock(),
                            run_id=run_id, lines=journal.clip(err.lines),
                        )  # fmt: skip
                    guard.append(directory, book, "run_end", clock(), outcome="failed")
                if isinstance(err, (LedgerRefused, StoreBusy)):
                    # refused before the list was stored or any order went: no switch (a busy
                    # store after the list is stored is raised as a plain `Refused`)
                    raise
                _engage_failed(directory, book, clock(), dry_run, f"run {run_id}: {err}", s)
                if isinstance(err, Refused) and not dry_run:
                    raise Refused(
                        *err.lines, "kill switch engaged (run_failed); release with `picks resume`"
                    ) from None
                raise
            if not dry_run:
                guard.append(directory, book, "run_end", clock(), outcome="ok")
    except LockHeld as err:
        if not dry_run:
            journal.note(directory, book, journal.REFUSED_LOCK, clock(), lines=[str(err)[:300]])
        raise _fail(f"refused: {err}") from None
    except Refused as err:  # missing paper keys, a stop between the gate and the run start
        if not dry_run and not journaled:
            journal.note(
                directory, book, journal.REFUSED_GATE, clock(), lines=journal.clip(err.lines)
            )
        raise


def _refusal_code(err: Refused, default: str) -> str:
    """The journal code of a refusal: a busy store has its own, so it is never read as a
    guard or list problem."""
    return journal.REFUSED_STORE_BUSY if isinstance(err, StoreBusy) else default


def _engage_failed(
    directory: Path, book: str, at: datetime, dry_run: bool, why: str, alert_to: Settings
) -> None:
    """A real run that fails or is refused engages the switch (a dry run never does)."""
    if not dry_run:
        guard.append(
            directory, book, "engage", at, alert_to=alert_to, cause=guard.RUN_FAILED, reason=why
        )


def store_splits(
    s: Settings, symbols: list[str], now: datetime
) -> dict[str, list[tuple[date, float]]]:
    """Stored splits known by `now` per symbol: (ex-date, ratio), the share-count multiplier.
    Waits for another process's write lock, then raises `StoreBusy`."""
    if not symbols or not Path(s.store.path).exists():
        return {}
    with read_store(s) as conn:
        return _splits(conn, symbols, now)


def _splits(
    conn: duckdb.DuckDBPyConnection, symbols: list[str], now: datetime
) -> dict[str, list[tuple[date, float]]]:
    out: dict[str, list[tuple[date, float]]] = {}
    for t in symbols:
        for sid in resolve_ids(conn, t, now.date(), now):
            for r in live_actions_as_of(conn, now, [sid]).iter_rows(named=True):
                if r["action_type"] == "split":
                    out.setdefault(t, []).append((r["ex_date"], float(r["ratio_or_amount"])))
    return out


def reconcile_now(
    s: Settings, directory: Path, cfg: PicksConfig, b: Broker, now: datetime
) -> list[reconcile.Break]:
    """Reconcile `cfg`'s book with stored splits applied to the expected quantities."""
    book = cfg.book
    symbols = sorted({x.symbol for x in reconcile.sent_orders(directory, book)})
    return reconcile.reconcile(
        b,
        directory,
        book,
        now,
        guard.GuardConfig().quantity_tolerance,
        store_splits(s, symbols, now),
    )


def _gate(
    s: Settings,
    directory: Path,
    cfg: PicksConfig,
    b: Broker,
    now: datetime,
    dry_run: bool,
    out: Callable[[str], None],
) -> bool:
    """The guard before any planning. True when the run is over (a liquidation ran); raises
    `Refused` when the switch is engaged or a trigger or a break stops it; else False."""
    book = cfg.book
    gcfg, risk = guard.GuardConfig(), s.risk
    state = guard.derive(guard.rows(directory, book), gcfg)
    if state.engaged:
        if state.cause == guard.HARD_LOSS:
            _liquidate(s, directory, cfg, b, now, dry_run, out)
            return True
        if _hard_loss_while_stopped(b, state, gcfg, risk):
            reason = f"equity below the hard loss line while stopped ({guard.explain(state)})"
            if not dry_run:
                guard.append(
                    directory, book, "engage", now, alert_to=s, cause=guard.HARD_LOSS, reason=reason
                )
            out("hard loss line crossed while stopped; liquidating, nothing else")
            _liquidate(s, directory, cfg, b, now, dry_run, out)
            return True
        raise Refused(guard.explain(state), "nothing submitted; release with `picks resume`")
    equity = b.account().equity
    cause = guard.triggers(state, equity, gcfg, risk)
    guard.append(directory, book, "equity", now, equity=equity)
    if cause is not None:
        reason = f"equity {equity:,.2f}, reference {state.reference}, high-water {state.high_water}"
        guard.append(directory, book, "engage", now, alert_to=s, cause=cause, reason=reason)
        if cause == guard.HARD_LOSS:
            out(f"hard loss line crossed ({reason}); liquidating, nothing else")
            _liquidate(s, directory, cfg, b, now, dry_run, out)
            return True
        raise Refused(f"kill switch engaged ({cause}): {reason}", "nothing submitted")
    _refuse_unlogged_holdings(directory, cfg, b)
    breaks = reconcile_now(s, directory, cfg, b, now)
    if breaks:
        guard.engage_on_breaks(directory, book, breaks, now, alert_to=s)
        raise Refused(
            *[f"BREAK {x.kind} {x.symbol}: {x.detail}" for x in breaks],
            "kill switch engaged (reconcile_break); nothing submitted",
        )
    return False


def _hard_loss_while_stopped(
    b: Broker, state: guard.SwitchState, gcfg: guard.GuardConfig, risk: RiskConfig
) -> bool:
    """Whether a book already stopped for another cause is also past the hard loss line. A
    broker read that fails leaves the stop as it is (the refusal still stands)."""
    try:
        return guard.triggers(state, b.account().equity, gcfg, risk) == guard.HARD_LOSS
    except Exception:
        return False


def _refuse_unlogged_holdings(directory: Path, cfg: PicksConfig, b: Broker) -> None:
    """A name the book opened before its order log existed has no `sent.jsonl` row, so the
    guard cannot verify or liquidate it. Refuse with the way out, without engaging."""
    logged = {x.symbol for x in reconcile.sent_orders(directory, cfg.book)}
    legacy = sorted((set(b.positions()) & record.opened_tickers(directory, cfg.book_id)) - logged)
    if legacy:
        raise Refused(
            f"refused: {', '.join(legacy)} opened before the order log existed (no sent.jsonl "
            f"row for book {cfg.book}), so the guard cannot verify them",
            "close them by hand at the broker, then run again; nothing submitted",
        )


def _liquidate(
    s: Settings,
    directory: Path,
    cfg: PicksConfig,
    b: Broker,
    now: datetime,
    dry_run: bool,
    out: Callable[[str], None],
) -> None:
    """Sell every long and cover every short the book itself holds, nothing else: only names
    it opened, capped at what its own filled orders say, never a name whose sign the broker
    and the book disagree on, never one with an order still open.

    The store is read once, for the strategy book's open paper window and the stored splits.
    When another process holds it past `store.lock_retry_seconds` (#3939), the sells still go
    from the broker's positions and the book's own records, and that both checks were
    unverified is printed and journaled. The cap at the book's own filled quantity keeps any
    other book's shares; without the splits that cap is right after a forward split (it sells
    less) but too high after an unseen reverse split, so a name whose broker quantity is below
    the book's own unadjusted quantity is skipped until the store can be read."""
    book = cfg.book
    if not Path(s.store.path).exists():
        raise Refused(f"refused: no store at {s.store.path}; cannot check for an open window")
    symbols = sorted({x.symbol for x in reconcile.sent_orders(directory, book)})
    store_checked = True
    try:
        with read_store(s) as conn:
            window = open_window(conn, cfg.book_id)
            splits = _splits(conn, symbols, now)
    except StoreBusy as err:
        store_checked, window, splits = False, None, {}
        out(
            f"  ATTENTION store busy ({err.lines[0].removeprefix('refused: ')}): the strategy "
            "window and stored splits are unverified; liquidating only what the book's own "
            "filled orders hold"
        )
    if window is not None:
        raise Refused(
            "refused: the strategy book has an open paper window on this account; "
            "liquidating could sell its positions. Close it or resolve by hand."
        )
    mine = record.opened_tickers(directory, cfg.book_id)
    raw = {sym: p.quantity for sym, p in b.positions().items()}
    own = reconcile.book_holdings(
        b, directory, book, splits, now.astimezone(reconcile.NEW_YORK).date()
    )
    held: dict[str, float] = {}
    for sym, q in sorted(raw.items()):
        mine_q = own.get(sym, 0.0)
        capped = min(q, mine_q) if q > 0 else max(q, mine_q)
        if sym not in mine:
            out(f"  not liquidating {sym}: the pick book never opened it")
        elif mine_q == 0 or (q > 0) != (mine_q > 0):
            out(f"  not liquidating {sym}: the book holds {mine_q:g}, the broker {q:g}")
        elif not store_checked and abs(q) < abs(mine_q):
            # maybe a reverse split the unread store knows: the book's share is not knowable
            out(
                f"  ATTENTION {sym}: not liquidating while the store is busy: the broker holds "
                f"{q:g}, under the book's {mine_q:g} before splits; retried next run"
            )
        elif capped != q:
            out(f"  {sym}: liquidating {capped:g} of {q:g}; the rest is not the book's")
            held[sym] = capped
        else:
            held[sym] = q
    busy = {o.symbol for o in b.open_orders()}
    for sym in sorted(busy & set(held)):
        out(f"  not liquidating {sym}: an order for it is still open")
        del held[sym]
    decimals = s.alpaca.quantity_decimals or 0
    earlier = set(guard.capped_symbols(guard.rows(directory, book)))
    for sym in sorted(earlier & set(held)):
        out(
            f"  ATTENTION {sym}: skipped at the attempt cap earlier; "
            "check by hand, then `picks resume`"
        )
        del held[sym]
    attempts = {sym: _closed_attempts(b, now, book, sym, held[sym], decimals) for sym in held}
    for sym in sorted(s_ for s_, n in attempts.items() if n >= ATTEMPT_CAP):
        # one stuck name never stops the rest (#3785): skip it, say so, record it for `status`
        out(
            f"  ATTENTION {sym}: {ATTEMPT_CAP} liquidation orders ended without closing it; "
            "not retried, check by hand"
        )
        if not dry_run:
            guard.append(
                directory, book, "liq_capped", now, alert_to=s, symbol=sym, attempts=attempts[sym]
            )
        del held[sym], attempts[sym]
    requests = guard.liquidation_orders(held, now.date(), book, decimals, attempts)
    if not requests:
        left = (
            "nothing else to liquidate"
            if guard.capped_symbols(guard.rows(directory, book))
            else "nothing to liquidate"
        )
        out(f"book {book}: stopped (hard_loss), {left}; release with `picks resume`")
        return
    for r in requests:
        verb = "would " if dry_run else ""
        out(f"  {verb}liquidate {r.side.value} {r.symbol} {r.quantity} sh [{r.client_order_id}]")
    if dry_run:
        return

    def remember(r: OrderRequest) -> None:
        reconcile.note_sent(directory, book, r, now)
        record.note_opened(directory, cfg.book_id, r.symbol, now)

    for r in requests:
        journal.note(
            directory, book, journal.LIQUIDATION, now,
            f"liq:{r.client_order_id}", symbol=r.symbol, side=r.side.value, quantity=r.quantity,
            store_checked=store_checked,
        )  # fmt: skip
    outcome = "not sent (the run failed)"
    try:
        submit_supplied_orders(
            b,
            requests,
            positions=held,
            max_orders=len(requests),  # shrinking risk is never capped by the per-run limit
            quantity_decimals=decimals,
            before_submit=remember,
            allow_short=True,  # only closes are sent: sell_to_close and buy_to_close
        )
        outcome = "sent"
    except SuppliedOrderError as err:
        outcome = f"refused ({err})"
        raise Refused(f"refused: {err}") from None
    finally:  # after the orders, so an alert never delays them (#3940)
        guard.notify(
            s,
            book,
            now,
            f"pick book {book}: liquidation {outcome}, {len(requests)} order(s): "
            + "; ".join(
                f"{r.side.value} {r.symbol} {r.quantity} [{r.client_order_id}]" for r in requests
            ),
        )


ATTEMPT_CAP = 20
_ENDED_UNFILLED = frozenset({OrderStatus.CANCELLED, OrderStatus.EXPIRED, OrderStatus.REJECTED})


def _closed_attempts(
    b: Broker, now: datetime, book: str, sym: str, qty: float, decimals: int
) -> int:
    """How many of today's liquidation orders for `sym` the broker already ended without
    closing it, at most `ATTEMPT_CAP`. A send the broker never saw (unsure) counts as none, so
    its id is reused."""
    n = 0
    while n < ATTEMPT_CAP:
        (probe,) = guard.liquidation_orders({sym: qty}, now.date(), book, decimals, {sym: n})
        try:
            order = b.get_order(probe.client_order_id)
        except UnknownOrderError:
            return n
        if order.status not in _ENDED_UNFILLED:
            return n  # open, or filled (a fill that raced the holdings read is not a failure)
        n += 1
    return n  # at the cap: the caller skips this name


def _run(
    file: Path,
    dry_run: bool,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    b: Broker,
    out: Callable[[str], None],
    cfg: PicksConfig,
    run_id: str | None = None,
) -> None:
    s, now = settings(), clock()
    risk = s.risk
    prof = cfg.profile
    directory = picks_dir(s, cfg)
    try:
        picks = parse_pick_file(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
        raise _fail(f"bad pick file: {err}") from None
    if prof.list_source == "screen":
        try:
            screens.verify_control_list(picks, s.store.path, cfg, risk)
        except (screens.ScreenError, record.RecordError) as err:
            raise _fail(f"bad pick file: {err}") from None
    try:
        session = next_session(picks.list_date)
        closed = session_close(picks.list_date)
        opens_at = session_open(session)
    except ValueError as err:
        raise _fail(f"bad list date: {err}") from None
    if now < closed:
        raise _fail("the list is dated before its Friday close has passed")
    if now >= opens_at:
        raise _fail(f"session {session} has opened; orders go before the open (stale list)")
    if not Path(s.store.path).exists():
        raise _fail(f"no store at {s.store.path}")
    tickers = [p.ticker for p in picks.picks]
    with read_store(s) as conn:
        window_open = open_window(conn, cfg.book_id) is not None
        raw = store_facts(conn, tickers, now, cfg.liquidity_window)
        borrow = store_shortable(conn, tickers, now) if prof.allow_short else {}
        sectors = store_sectors(conn, tickers, now) if prof.sector_cap is not None else None
    positions = {sym: p.quantity for sym, p in b.positions().items()}
    problems = account_guard(
        strategy_window_open=window_open,
        positions=positions,
        opened_by_picks=record.opened_tickers(directory, cfg.book_id),
    )
    assets = b.assets(sorted({*tickers, *positions}))
    facts = {
        t: Facts(assets.get(t), raw[t][1], raw[t][0], raw[t][2], borrow.get(t)) for t in tickers
    }
    prior = _known(
        [x for x in record.stored_lists(directory) if x.list_date < picks.list_date], now
    )
    with read_store(s) as conn:
        due = stated_exits(conn, [*prior, picks], picks.list_date, now)
    # a name past its stated hold or at its sell condition is closed like an aged one (#3941)
    aged = aged_out(prior, picks, session, prof.max_hold_sessions) | set(due)
    problems += validate(
        picks, facts, cfg, risk, order_session=session, sectors=sectors, aged=aged,
        positions=positions,
    )  # fmt: skip
    if prof.list_source == "screen":
        # verified above as the recorded screen list: a night with no hit is a real, empty
        # list, and the book sells what it holds (any other book's empty list stays refused)
        problems = [x for x in problems if x != "empty list"]
    if problems:
        raise Refused(*[f"refused: {line}" for line in problems])
    held = _held_prices(s, positions, now)
    stale = [
        f"{t}: held, last close {d} is older than the list"
        for t, (d, _) in sorted(held.items())
        if d is None or d < picks.list_date
    ]
    stale += [f"{t}: held, no price" for t in sorted(set(positions) - set(held))]
    if stale:
        raise Refused(*[f"refused: {line}" for line in stale])
    prices = {sym: p for sym, (_, p) in held.items()}
    prices.update({t: f.close for t, f in facts.items() if f.close is not None})
    with read_store(s) as conn:
        factors = split_factors(conn, sorted(prices), picks.list_date, session, now)
    # whether the broker has applied a split yet is unknowable here: such a list is refused
    splitting = sorted(t for t, f in factors.items() if f != 1.0)
    if splitting:
        raise Refused(
            *[
                f"refused: {t}: a split takes effect by the entry session; drop the name or "
                "run after it is applied and the store knows it"
                for t in splitting
            ]
        )
    account = b.account()
    for t in sorted(aged):
        if t in due:
            out(f"  {t}: {due[t].code} ({due[t].detail}), closed whatever the list says")
        else:
            out(f"  {t}: held {prof.max_hold_sessions} sessions, closed whatever the list says")
    try:
        orders = plan_orders(
            picks,
            positions,
            prices,
            account.equity,
            account.cash,
            risk,
            cfg,
            s.alpaca.quantity_decimals or 0,
            session,
            frozenset(aged),
        )
    except (ValueError, KeyError) as err:
        raise _fail(f"refused: {err}") from None
    placed: dict[str, list[str]] = {}
    for o in orders:
        placed.setdefault(o.request.symbol, []).append(o.request.client_order_id)
    mode = "DRY RUN" if dry_run else "SENDING"
    out(
        f"{mode}: book {cfg.book}, list {picks.list_date}, orders for session {session}, "
        f"account {cfg.book_id}"
    )
    from tradepartner.picks.ledger_cmd import record_run

    text = file.read_text(encoding="utf-8")
    # check the ledger rows first (a refusal must come before the list is stored)
    record_run(
        s, cfg, picks, text, now, placed, write=False, out=out if dry_run else lambda _: None,
        aged=frozenset(aged),
    )  # fmt: skip
    if not dry_run:
        try:
            record.store_list(
                directory, picks, now, prof.max_lists, weekly=prof.cadence == "weekly"
            )
        except record.RecordError as err:
            raise _fail(f"refused: {err}") from None
    if not dry_run:
        # written before any order goes, so no outcome can be observed first
        record_run(s, cfg, picks, text, now, placed, write=True, out=out, aged=frozenset(aged))
        journal.note_plan(
            directory, cfg.book, now, list_date=picks.list_date, session=session,
            picks=[(p.ticker, p.weight) for p in picks.picks], cuts=picks.cuts,
            closes=[(o.request.symbol, o.note) for o in orders if o.note in ("sell", "cover")],
            aged=aged, stated={t: d.code for t, d in due.items()},
        )  # fmt: skip
    try:
        sent_lines = send_orders(
            b,
            orders,
            directory,
            now,
            cfg.book_id,
            dry_run=dry_run,
            positions=positions,
            max_orders=risk.max_orders_per_run,
            quantity_decimals=s.alpaca.quantity_decimals or 0,
            allow_short=prof.allow_short,
            clock=clock,
            stop_at=opens_at,
            book=cfg.book,
            run_id=None if dry_run else run_id,
        )
    finally:
        if not dry_run:  # after the orders, never before: a record must not delay or stop them
            _journal_risk(s, cfg, picks, now, out)
    for line in sent_lines:
        out(line)
    if not dry_run:
        record.note_equity(directory, now, account.equity)
    if not orders:
        out("  nothing to do")


def _journal_risk(
    s: Settings, cfg: PicksConfig, picks: PickList, now: datetime, out: Callable[[str], None]
) -> None:
    """Record the list's risk in the management journal (#3870) after its orders went. Never
    raises (an import failure included): a failure is one warning line."""
    try:
        from tradepartner.picks.journal_cmd import note_list_risk

        note_list_risk(s, cfg, picks, now, out)
    except Exception as err:
        out(f"  warning: the journal risk row was not recorded ({type(err).__name__})")


@dataclass(frozen=True)
class BookScoring:
    """What scoring one book needs: the plan (after the book's own hold limit), the prices
    for it and the random-control paths, and the list dates whose control was skipped for
    want of a borrow snapshot."""

    plan: list[Rebalance]
    market: Market
    days: list[date]
    paths: list[list[Rebalance]]
    blind: list[date]


def prepare_scoring(
    conn: duckdb.DuckDBPyConnection, cfg: PicksConfig, lists: list[PickList], now: datetime
) -> BookScoring:
    """The plan, prices and random-control paths `report_picks` scores, for the selected
    book `cfg`: effective targets under the book's hold limit, names resolved as of the
    session they first appear, each draw's universe as of its own list's recorded time, and
    shorts only in names shortable at that time. Raises `Refused` with no stored close."""
    prof = cfg.profile
    plan = [
        Rebalance(next_session(x.list_date), w)
        for x, w in zip(
            lists,
            effective_targets(lists, prof.max_hold_sessions, stated_drops(conn, lists, now)),
            strict=True,
        )
    ]
    names = {t for rb in plan for t in rb.weights} | set(cfg.benchmarks)
    market = load_series(conn, sorted(names), plan[0].session, now, resolve_on=first_sessions(plan))
    days = sorted(set().union(*(set(v) for v in market.closes.values())))
    days = [d for d in days if d >= plan[0].session]
    if not days:
        raise _fail("no stored closes from the first entry session; ingest first")
    universes = control_universes(conn, lists, plan, cfg) if cfg.control_draws else {}
    skip_control = False
    blind: list[date] = []
    short_universes: dict[date, list[str]] | None = None
    if universes and prof.allow_short:
        short_universes = {}
        for x, rb in zip(lists, plan, strict=True):
            # the borrow snapshot as of the list's own decision time, as `run` read it
            known = x.known_at or datetime.max.replace(tzinfo=UTC)
            ok = shortable_symbols(conn, known)
            if ok is not None:
                short_universes[rb.session] = [
                    t for t in universes[rb.session] if alpaca_symbol(t) in ok
                ]
            elif any(w < 0 for w in rb.weights.values()):
                blind.append(x.list_date)
        skip_control = bool(blind)
        short_universes = short_universes or None
    paths = (
        []
        if skip_control
        else draw_paths(plan, universes, cfg.control_draws, cfg.control_seed, short_universes)
    )
    extra = sorted({t for path in paths for rb in path for t in rb.weights} - names)
    if extra:
        more = load_series(conn, extra, plan[0].session, now, resolve_on=first_sessions(*paths))
        market = Market(
            {**market.opens, **more.opens},
            {**market.closes, **more.closes},
            {**market.dividends, **more.dividends},
            {**market.splits, **more.splits},
            {**market.delisted, **more.delisted},
        )
    return BookScoring(plan, market, days, paths, blind)


def report_picks(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
    book: str = "slow",
) -> None:
    """Score the stored lists of `book` from stored prices against SPY, QQQ and a random
    control, with the book's net and gross exposure."""
    s, cfg, now = settings(), PicksConfig().select(book), clock()
    prof = cfg.profile
    lists = record.stored_lists(picks_dir(s, cfg))
    if not lists:
        raise _fail("no stored lists yet")
    with read_store(s) as conn:
        sc = prepare_scoring(conn, cfg, lists, now)
    plan, market, days, paths = sc.plan, sc.market, sc.days, sc.paths
    if sc.blind:
        out(
            "  flag: no borrow snapshot stored by the decision time of the lists dated "
            f"{', '.join(map(str, sc.blind))}; the random control is skipped, not drawn "
            "from a different short universe"
        )

    cost_bp = cfg.book_cost_bp

    def run(p: list[Rebalance]) -> Scored:
        return simulate(p, market, days, cfg.start_cash, cost_bp)

    result = run(plan)
    out(
        f"book {cfg.book} ({prof.cadence}): {len(lists)} lists, {plan[0].session} to {days[-1]}, "
        f"${cfg.start_cash:,.0f} start, {cost_bp:g} bp per traded dollar; "
        f"models: {sorted({x.model for x in lists})}"
    )
    out(_line("book", result.equity, cfg.start_cash))
    if result.min_cash < -1e-6:
        out(f"  flag: cash went negative (lowest {result.min_cash:,.2f})")
    if prof.allow_short:
        out(
            "  note: borrow fees and the short-proceeds rebate are not scored: shorts are limited "
            "to easy-to-borrow names, which carry no fee"
        )
    if result.gross:
        g, n = list(result.gross.values()), list(result.net.values())
        out(
            f"exposure: gross mean {sum(g) / len(g):.2f} max {max(g):.2f} last {g[-1]:.2f}; "
            f"net mean {sum(n) / len(n):+.2f} min {min(n):+.2f} max {max(n):+.2f} last {n[-1]:+.2f}"
        )
    for t, c in sorted(result.no_open.items()):
        out(f"  flag: {t} had no open at {c} rebalance(s); the holding was kept, not traded")
    for t, c in sorted(result.carried.items()):
        out(f"  flag: {t} had no price on {c} day(s); carried at its last close")
    for t, d in sorted(result.delisted.items()):
        out(f"  flag: {t} delisted, closed out on {d} (no recovery value in the store)")
    spy_returns: dict[date, float] = {}
    for name in cfg.benchmarks:
        if name not in market.closes or plan[0].session not in market.opens.get(name, {}):
            out(f"{name}: no open on {plan[0].session}; ingest first")
            continue
        bench = run([Rebalance(plan[0].session, {name: 1.0})])
        out(_line(name, bench.equity, cfg.start_cash))
        if name == cfg.benchmarks[0]:
            spy_returns = daily_returns(bench.equity)
    mine = daily_returns(result.equity)
    shared = sorted(set(mine) & set(spy_returns))
    b = beta([mine[d] for d in shared], [spy_returns[d] for d in shared])
    out(f"beta to {cfg.benchmarks[0]}: {'n/a' if b is None else f'{b:.2f}'}")
    if result.turnover:
        mean_turnover = sum(result.turnover) / len(result.turnover)
        out(f"mean one-way turnover per rebalance: {mean_turnover:.1%}")
    if paths:
        finals = [list(run(p).equity.values())[-1] for p in paths]
        pct = percentile(list(result.equity.values())[-1], finals)
        out(f"random control ({len(paths)} paths, seed {cfg.control_seed}): book beats {pct:.0%}")


def split_factors(
    conn: duckdb.DuckDBPyConnection, tickers: list[str], after: date, upto: date, now: datetime
) -> dict[str, float]:
    """Per ticker the product of the split ratios with an ex-date after `after` up to and
    including `upto`, known at `now`: how many new shares one old share became."""
    out: dict[str, float] = {}
    for t in tickers:
        for sid in resolve_ids(conn, t, upto, now):
            factor = 1.0
            for r in live_actions_as_of(conn, now, [sid]).iter_rows(named=True):
                if r["action_type"] == "split" and after < r["ex_date"] <= upto:
                    factor *= r["ratio_or_amount"]
            out[t] = factor
    return out


def control_universes(
    conn: duckdb.DuckDBPyConnection,
    lists: list[PickList],
    plan: list[Rebalance],
    cfg: PicksConfig,
) -> dict[date, list[str]]:
    """Each week's control universe as of that list's own recorded decision time, so a fact
    learned later never changes an earlier draw."""
    out: dict[date, list[str]] = {}
    for x, rb in zip(lists, plan, strict=True):
        known = x.known_at or datetime.max.replace(tzinfo=UTC)
        out[rb.session] = eligible(conn, previous_session(rb.session), known, cfg)
    return out


def first_sessions(*plans: list[Rebalance]) -> dict[str, date]:
    """The first rebalance session each name appears in, over every plan given."""
    out: dict[str, date] = {}
    for plan in plans:
        for rb in plan:
            for t in rb.weights:
                out[t] = min(out.get(t, rb.session), rb.session)
    return out


def load_series(
    conn: duckdb.DuckDBPyConnection,
    tickers: list[str],
    since: date,
    now: datetime,
    resolve_on: Mapping[str, date] | None = None,
) -> Market:
    """Raw opens and closes, cash dividends, splits and delistings per ticker from `since`,
    as known at `now`. A ticker with several listings uses the one with the newest bar."""
    opens: dict[str, dict[date, float]] = {}
    closes: dict[str, dict[date, float]] = {}
    divs: dict[str, dict[date, float]] = {}
    splits: dict[str, dict[date, float]] = {}
    delisted: dict[str, tuple[date, bool]] = {}
    for t in tickers:
        best: tuple[date, str] | None = None
        for sid in resolve_ids(conn, t, (resolve_on or {}).get(t, since), now):
            row = conn.execute(
                "SELECT max(session) FROM prices_daily WHERE security_id = ? AND known_at <= ?",
                [sid, now],
            ).fetchone()
            if row and row[0] and (best is None or row[0] > best[0]):
                best = (row[0], sid)
        if best is None:
            continue
        sid = best[1]
        bars = conn.execute(
            "SELECT session, open, close FROM prices_daily WHERE security_id = ? AND known_at <= ? "
            "AND session >= ? QUALIFY row_number() OVER "
            "(PARTITION BY session ORDER BY known_at DESC) = 1",
            [sid, now, since],
        ).fetchall()
        opens[t] = {d: o for d, o, _ in bars}
        closes[t] = {d: c for d, _, c in bars}
        divs[t], splits[t] = {}, {}
        for r in live_actions_as_of(conn, now, [sid]).iter_rows(named=True):
            if r["ex_date"] >= since and r["action_type"] in ("dividend", "split"):
                into = divs if r["action_type"] == "dividend" else splits
                into[t][r["ex_date"]] = r["ratio_or_amount"]
        end = conn.execute(
            "SELECT d.effective_on, "
            "coalesce(bool_or(r.reason = 'bankruptcy'), FALSE) FROM delistings d "
            "LEFT JOIN delisting_reasons r ON r.security_id = d.security_id "
            "AND r.delisting_form = d.form AND r.delisting_filed_at = d.filed_at "
            "AND r.known_at <= ? WHERE d.security_id = ? AND d.known_at <= ? "
            "GROUP BY d.effective_on ORDER BY d.effective_on LIMIT 1",
            [now, sid, now],
        ).fetchone()
        if end is not None:
            delisted[t] = (end[0], bool(end[1]))
    return Market(opens, closes, divs, splits, delisted)


def eligible_rows(
    conn: duckdb.DuckDBPyConnection, on: date, now: datetime, cfg: PicksConfig
) -> list[tuple[str, str, float, float]]:
    """(security_id, ticker, last close, median dollar volume) of the securities whose last
    bar known at `now` is `on`, above the price floor, with median dollar volume over the
    liquidity window at or above the floor, and, where the store holds an assets snapshot,
    tradable then. The control's universe and the pack's."""
    rows = conn.execute(
        "WITH b AS (SELECT security_id, session, close, volume, row_number() OVER ("
        "PARTITION BY security_id ORDER BY session DESC) AS n FROM ("
        "SELECT security_id, session, close, volume FROM prices_daily "
        "WHERE known_at <= ? AND session <= ? QUALIFY row_number() OVER "
        "(PARTITION BY security_id, session ORDER BY known_at DESC) = 1)) "
        "SELECT DISTINCT a.security_id, l.ticker, a.close, a.dv FROM (SELECT security_id, "
        "max(session) AS last, max_by(close, session) AS close, "
        "median(close * volume) AS dv FROM b "
        "WHERE n <= ? GROUP BY security_id) a "
        "JOIN (SELECT security_id, ticker FROM listings WHERE valid_from <= ? "
        "AND known_at <= ? QUALIFY row_number() OVER (PARTITION BY security_id "
        "ORDER BY valid_from DESC, known_at DESC) = 1) l ON l.security_id = a.security_id "
        "WHERE a.last = ? AND a.close > ? AND a.dv >= ?",
        [
            now,
            on,
            cfg.liquidity_window,
            on,
            now,
            on,
            cfg.min_price,
            cfg.min_median_dollar_volume,
        ],
    ).fetchall()
    from tradepartner.universe import _tradable_symbols

    at = session_close(on)
    if _assets_snapshot_known(conn, at):
        ok = _tradable_symbols(conn, at)
        rows = [r for r in rows if alpaca_symbol(r[1]) in ok]
    return sorted(rows, key=lambda r: (r[1], r[0]))


def eligible(
    conn: duckdb.DuckDBPyConnection, on: date, now: datetime, cfg: PicksConfig
) -> list[str]:
    """Tickers of `eligible_rows` (the random control's universe)."""
    return sorted({r[1] for r in eligible_rows(conn, on, now, cfg)})


def _line(name: str, equity: dict[date, float], start_cash: float) -> str:
    values = [equity[d] for d in sorted(equity)]
    return (
        f"{name:<9} ${values[-1]:,.2f}  return {values[-1] / start_cash - 1:+.2%}  "
        f"max drawdown {max_drawdown(values):.2%}"
    )


def send_orders(
    b: Broker,
    orders: list[PlannedOrder],
    directory: Path,
    now: datetime,
    book_id: str,
    *,
    dry_run: bool,
    positions: Mapping[str, float],
    max_orders: int,
    quantity_decimals: int = 0,
    allow_short: bool = False,
    clock: Callable[[], datetime] | None = None,
    stop_at: datetime | None = None,
    book: str | None = None,
    run_id: str | None = None,
) -> list[str]:
    """Send each order once through the execution wrapper's supplied-order entry point (a
    repeated client order id is never sent again); with `dry_run` only describe them.
    Returns the lines to print."""
    notes = {o.request.client_order_id: o.note for o in orders}

    def size(r: OrderRequest) -> str:
        return f"${r.notional:.2f}" if r.notional is not None else f"{r.quantity} sh"

    if dry_run:
        return [
            f"  would {o.note} {o.request.symbol} {size(o.request)} [{o.request.client_order_id}]"
            for o in orders
        ]
    if run_id is None:
        # every real send belongs to a `run_picks` run that passed the guard (#3794)
        raise Refused("refused: a real send needs a guarded run (no run id); nothing sent")
    if not guard.run_is_open(guard.rows(directory, book or book_id), run_id):
        # the id must be a run `run_picks` started and has not ended (#3794, Greptile)
        raise Refused(f"refused: run {run_id} is not an open guarded run; nothing sent")
    requests = [o.request for o in orders]

    def before(r: OrderRequest) -> None:
        # the clock is read again before every real send: a slow run must not cross the open
        if clock is not None and stop_at is not None and clock() >= stop_at:
            raise Refused("the session opened mid-batch; the remaining orders were not sent")
        if guard.engaged_apart_from(guard.rows(directory, book or book_id), run_id):
            # `picks stop` writes without the run lock: re-read the switch before every send
            raise Refused("the kill switch was engaged mid-run; the remaining orders were not sent")
        reconcile.note_sent(directory, book or book_id, r, now)
        record.note_opened(directory, book_id, r.symbol, now)

    try:
        sent = submit_supplied_orders(
            b,
            requests,
            positions=positions,
            max_orders=max_orders,
            quantity_decimals=quantity_decimals,
            allow_short=allow_short,
            # remembered just before each real send, so a crash cannot lose it and a
            # refused batch marks nothing
            before_submit=before,
        )
    except SuppliedOrderError as err:
        raise Refused(f"refused: {err}") from None
    return [
        f"  sent {notes[r.client_order_id]} {r.symbol} {size(r)}"
        if was_sent
        else f"  already sent {r.client_order_id}"
        for r, was_sent in sent
    ]


def _known(lists: list[PickList], now: datetime) -> list[PickList]:
    """The stored lists known by `now` (a list with no recorded time counts as known)."""
    return [x for x in lists if x.known_at is None or x.known_at <= now]


def stated_exits(
    conn: duckdb.DuckDBPyConnection, lists: list[PickList], last_close: date, now: datetime
) -> dict[str, stated_exit.Due]:
    """The names of the newest of `lists` due to close on their own stated hold or sell
    condition by `last_close`, from raw closes and splits known by `now` (#3941)."""
    starts = [
        e[0] for p in (lists[-1].picks if lists else ()) if (e := stated_exit.entry_session(
            lists, p.ticker)) is not None
    ]  # fmt: skip
    if not starts:
        return {}
    names = sorted({p.ticker for p in lists[-1].picks if p.weight != 0})
    market = load_series(conn, names, previous_session(min(starts)), now)
    return stated_exit.due_exits(lists, last_close, market.closes, market.splits)


def stated_drops(
    conn: duckdb.DuckDBPyConnection, lists: list[PickList], now: datetime
) -> list[set[str]]:
    """Per stored list, the names `picks run` closed on their own stated terms when it ran
    that list: judged as known at the list's own time (`now` for one with no time), so the
    score drops what the orders dropped. Mid-cycle `picks manage` exits are not included."""
    out: list[set[str]] = []
    for i, x in enumerate(lists):
        at = x.known_at or now
        out.append(set(stated_exits(conn, _known(lists[: i + 1], at), x.list_date, at)))
    return out


def _held_prices(
    s: Settings, positions: dict[str, float], now: datetime
) -> dict[str, tuple[date | None, float]]:
    """(session, close) of each held name's last bar, to value sells."""
    if not positions:
        return {}
    with read_store(s) as conn:
        found = store_facts(conn, sorted(positions), now, 1)
    return {t: (v[0], v[1]) for t, v in found.items() if v[1] is not None}
