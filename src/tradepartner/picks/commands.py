"""`tradepartner picks run|report`: the I/O edge of the pick book. Dry run by default."""

from __future__ import annotations

import statistics
from collections.abc import Callable, Mapping
from datetime import UTC, date, datetime
from pathlib import Path

import duckdb

from tradepartner.adapters.broker import Broker, OrderRequest
from tradepartner.calendar import next_session, previous_session, session_close, session_open
from tradepartner.config import RiskConfig, Settings
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.execution.wrapper import SuppliedOrderError, submit_supplied_orders
from tradepartner.picks import guard, reconcile, record
from tradepartner.picks.rules import (
    Facts,
    PicksConfig,
    PlannedOrder,
    Refused,
    account_guard,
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
from tradepartner.store.asof import live_actions_as_of
from tradepartner.store.journal import open_window

BrokerFactory = Callable[[Settings, Callable[[], datetime], str], Broker]


def picks_dir(s: Settings, cfg: PicksConfig) -> Path:
    """The records directory: `data_dir` under the store's folder unless it is absolute."""
    return Path(s.store.path).parent / cfg.data_dir


def _fail(message: str) -> Refused:
    return Refused(message)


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


def run_picks(
    file: Path,
    dry_run: bool,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
    out: Callable[[str], None],
) -> None:
    """Validate the list, store it, and send (or with dry_run only print) the orders.
    Holds the book's run lock, so `paper start` and a second run cannot race it. The guard
    comes first: an engaged kill switch, a loss trigger or a reconciliation break refuses
    the run (a hard loss liquidates instead); a failed or refused real run engages it."""
    s, cfg = settings(), PicksConfig()
    directory, book = picks_dir(s, cfg), cfg.book_id
    try:
        with run_lock(s, book):
            b = broker(s, clock, book)
            try:
                if _gate(s, directory, book, b, clock(), dry_run, out):
                    return
            except Refused:
                raise
            except Exception as err:
                # a failed liquidation keeps its hard_loss cause; it is retried next run
                if not guard.derive(guard.rows(directory, book), guard.GuardConfig()).engaged:
                    _engage_failed(directory, book, clock(), dry_run, f"guard check failed: {err}")
                raise
            run_id = f"{book}-{clock().astimezone(UTC):%Y%m%dT%H%M%S%f}"
            if not dry_run:
                guard.append(directory, book, "run_start", clock(), run_id=run_id)
            try:
                _run(file, dry_run, settings, clock, b, out)
            except Exception as err:
                if not dry_run:
                    guard.append(directory, book, "run_end", clock(), outcome="failed")
                _engage_failed(directory, book, clock(), dry_run, f"run {run_id}: {err}")
                if isinstance(err, Refused) and not dry_run:
                    raise Refused(
                        *err.lines, "kill switch engaged (run_failed); release with `picks resume`"
                    ) from None
                raise
            if not dry_run:
                guard.append(directory, book, "run_end", clock(), outcome="ok")
    except LockHeld as err:
        raise _fail(f"refused: {err}") from None


def _engage_failed(directory: Path, book: str, at: datetime, dry_run: bool, why: str) -> None:
    """A real run that fails or is refused engages the switch (a dry run never does)."""
    if not dry_run:
        guard.append(directory, book, "engage", at, cause=guard.RUN_FAILED, reason=why)


def _gate(
    s: Settings,
    directory: Path,
    book: str,
    b: Broker,
    now: datetime,
    dry_run: bool,
    out: Callable[[str], None],
) -> bool:
    """The guard before any planning. True when the run is over (a liquidation ran); raises
    `Refused` when the switch is engaged or a trigger or a break stops it; else False."""
    gcfg, risk = guard.GuardConfig(), RiskConfig()
    state = guard.derive(guard.rows(directory, book), gcfg)
    if state.engaged:
        if state.cause == guard.HARD_LOSS:
            _liquidate(s, directory, book, b, now, dry_run, out)
            return True
        raise Refused(guard.explain(state), "nothing submitted; release with `picks resume`")
    equity = b.account().equity
    cause = guard.triggers(state, equity, gcfg, risk)
    guard.append(directory, book, "equity", now, equity=equity)
    if cause is not None:
        reason = f"equity {equity:,.2f}, reference {state.reference}, high-water {state.high_water}"
        guard.append(directory, book, "engage", now, cause=cause, reason=reason)
        if cause == guard.HARD_LOSS:
            out(f"hard loss line crossed ({reason}); liquidating, nothing else")
            _liquidate(s, directory, book, b, now, dry_run, out)
            return True
        raise Refused(f"kill switch engaged ({cause}): {reason}", "nothing submitted")
    breaks = reconcile.reconcile(b, directory, book, now, gcfg.quantity_tolerance)
    if breaks:
        guard.engage_on_breaks(directory, book, breaks, now)
        raise Refused(
            *[f"BREAK {x.kind} {x.symbol}: {x.detail}" for x in breaks],
            "kill switch engaged (reconcile_break); nothing submitted",
        )
    return False


def _liquidate(
    s: Settings,
    directory: Path,
    book: str,
    b: Broker,
    now: datetime,
    dry_run: bool,
    out: Callable[[str], None],
) -> None:
    """Sell every long and cover every short the account holds, nothing else."""
    if not Path(s.store.path).exists():
        raise Refused(f"refused: no store at {s.store.path}; cannot check for an open window")
    with duckdb.connect(s.store.path, read_only=True) as conn:
        if open_window(conn, book) is not None:
            raise Refused(
                "refused: the strategy book has an open paper window on this account; "
                "liquidating could sell its positions. Close it or resolve by hand."
            )
    mine = record.opened_tickers(directory, book)
    own = reconcile.book_holdings(b, directory, book)
    raw = {sym: p.quantity for sym, p in b.positions().items()}
    everything = {}
    for sym, q in raw.items():
        mine_q = own.get(sym, 0.0)
        capped = min(q, mine_q) if q > 0 else max(q, mine_q)
        if sym not in mine or capped == 0 or (q > 0) != (mine_q > 0):
            out(f"  not liquidating {sym}: the pick book never opened it")
        elif capped != q:
            out(f"  {sym}: liquidating {capped:g} of {q:g}; the rest is not the book's")
            everything[sym] = capped
        else:
            everything[sym] = q
    busy = {o.symbol for o in b.open_orders()}
    for sym in sorted(busy & mine & set(everything)):
        out(f"  not liquidating {sym}: an order for it is still open")
    held = {sym: q for sym, q in everything.items() if sym in mine and sym not in busy}
    decimals = s.alpaca.quantity_decimals or 0
    requests = guard.liquidation_orders(held, now.date(), book, decimals)
    if not requests:
        out(f"book {book}: stopped (hard_loss), nothing to liquidate; release with `picks resume`")
        return
    for r in requests:
        verb = "would " if dry_run else ""
        out(f"  {verb}liquidate {r.side.value} {r.symbol} {r.quantity} sh [{r.client_order_id}]")
    if dry_run:
        return

    def remember(r: OrderRequest) -> None:
        reconcile.note_sent(directory, book, r, now)
        record.note_opened(directory, book, r.symbol, now)

    try:
        submit_supplied_orders(
            b,
            requests,
            positions=held,
            max_orders=len(requests),  # shrinking risk is never capped by the per-run limit
            quantity_decimals=decimals,
            before_submit=remember,
            liquidating=True,
        )
    except SuppliedOrderError as err:
        raise Refused(f"refused: {err}") from None


def _run(
    file: Path,
    dry_run: bool,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    b: Broker,
    out: Callable[[str], None],
) -> None:
    s, cfg, risk, now = settings(), PicksConfig(), RiskConfig(), clock()
    directory = picks_dir(s, cfg)
    try:
        picks = parse_pick_file(file.read_text(encoding="utf-8"))
    except (OSError, ValueError) as err:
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
    with duckdb.connect(s.store.path, read_only=True) as conn:
        window_open = open_window(conn, cfg.book_id) is not None
        raw = store_facts(conn, tickers, now, cfg.liquidity_window)
    positions = {sym: p.quantity for sym, p in b.positions().items()}
    problems = account_guard(
        strategy_window_open=window_open,
        positions=positions,
        opened_by_picks=record.opened_tickers(directory, cfg.book_id),
    )
    assets = b.assets(sorted({*tickers, *positions}))
    facts = {t: Facts(assets.get(t), raw[t][1], raw[t][0], raw[t][2]) for t in tickers}
    problems += validate(picks, facts, cfg, risk, order_session=session)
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
    account = b.account()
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
        )
    except (ValueError, KeyError) as err:
        raise _fail(f"refused: {err}") from None
    mode = "DRY RUN" if dry_run else "SENDING"
    out(f"{mode}: list {picks.list_date}, orders for session {session}, book {cfg.book_id}")
    if not dry_run:
        try:
            record.store_list(directory, picks, now, cfg.weeks)
        except record.RecordError as err:
            raise _fail(f"refused: {err}") from None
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
    )
    for line in sent_lines:
        out(line)
    if not dry_run:
        record.note_equity(directory, now, account.equity)
    if not orders:
        out("  nothing to do")


def report_picks(
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    out: Callable[[str], None],
) -> None:
    """Score the stored lists from stored prices against SPY, QQQ and a random control."""
    s, cfg, now = settings(), PicksConfig(), clock()
    lists = record.stored_lists(picks_dir(s, cfg))
    if not lists:
        raise _fail("no stored lists yet")
    plan = [
        Rebalance(next_session(x.list_date), {p.ticker: p.weight for p in x.picks}) for x in lists
    ]
    with duckdb.connect(s.store.path, read_only=True) as conn:
        names = {t for rb in plan for t in rb.weights} | set(cfg.benchmarks)
        market = load_series(conn, sorted(names), plan[0].session, now)
        days = sorted(set().union(*(set(v) for v in market.closes.values())))
        days = [d for d in days if d >= plan[0].session]
        if not days:
            raise _fail("no stored closes from the first entry session; ingest first")
        universes = (
            {rb.session: eligible(conn, previous_session(rb.session), now, cfg) for rb in plan}
            if cfg.control_draws
            else {}
        )
        paths = draw_paths(plan, universes, cfg.control_draws, cfg.control_seed)
        extra = sorted({t for path in paths for rb in path for t in rb.weights} - names)
        if extra:
            more = load_series(conn, extra, plan[0].session, now)
            market = Market(
                {**market.opens, **more.opens},
                {**market.closes, **more.closes},
                {**market.dividends, **more.dividends},
                {**market.splits, **more.splits},
                {**market.delisted, **more.delisted},
            )

    def run(p: list[Rebalance]) -> Scored:
        return simulate(p, market, days, cfg.start_cash, cfg.cost_bp)

    book = run(plan)
    out(
        f"{len(lists)} lists, {plan[0].session} to {days[-1]}, ${cfg.start_cash:,.0f} start, "
        f"{cfg.cost_bp:g} bp per traded dollar; models: {sorted({x.model for x in lists})}"
    )
    out(_line("book", book.equity, cfg.start_cash))
    for t, n in sorted(book.carried.items()):
        out(f"  flag: {t} had no price on {n} day(s); carried at its last close")
    for t, d in sorted(book.delisted.items()):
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
    mine = daily_returns(book.equity)
    shared = sorted(set(mine) & set(spy_returns))
    b = beta([mine[d] for d in shared], [spy_returns[d] for d in shared])
    out(f"beta to {cfg.benchmarks[0]}: {'n/a' if b is None else f'{b:.2f}'}")
    if book.turnover:
        mean_turnover = sum(book.turnover) / len(book.turnover)
        out(f"mean one-way turnover per rebalance: {mean_turnover:.1%}")
    if paths:
        finals = [list(run(p).equity.values())[-1] for p in paths]
        pct = percentile(list(book.equity.values())[-1], finals)
        out(f"random control ({len(paths)} paths, seed {cfg.control_seed}): book beats {pct:.0%}")


def load_series(
    conn: duckdb.DuckDBPyConnection, tickers: list[str], since: date, now: datetime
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
        for sid in resolve_ids(conn, t, since, now):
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
    from tradepartner.universe import _assets_snapshot_known, _tradable_symbols

    at = session_close(on)
    if _assets_snapshot_known(conn, at):
        from tradepartner.adapters.alpaca_prices import alpaca_symbol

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
    requests = [o.request for o in orders]

    def remember(r: OrderRequest) -> None:
        reconcile.note_sent(directory, book_id, r, now)
        record.note_opened(directory, book_id, r.symbol, now)

    try:
        sent = submit_supplied_orders(
            b,
            requests,
            positions=positions,
            max_orders=max_orders,
            quantity_decimals=quantity_decimals,
            # remembered just before each real send, so a crash cannot lose it and a
            # refused batch marks nothing
            before_submit=remember,
        )
    except SuppliedOrderError as err:
        raise Refused(f"refused: {err}") from None
    return [
        f"  sent {notes[r.client_order_id]} {r.symbol} {size(r)}"
        if was_sent
        else f"  already sent {r.client_order_id}"
        for r, was_sent in sent
    ]


def _held_prices(
    s: Settings, positions: dict[str, float], now: datetime
) -> dict[str, tuple[date | None, float]]:
    """(session, close) of each held name's last bar, to value sells."""
    if not positions:
        return {}
    with duckdb.connect(s.store.path, read_only=True) as conn:
        found = store_facts(conn, sorted(positions), now, 1)
    return {t: (v[0], v[1]) for t, v in found.items() if v[1] is not None}
