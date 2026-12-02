"""`tradepartner picks run|report`: the I/O edge of the pick book. Dry run by default."""

from __future__ import annotations

import statistics
from collections.abc import Callable
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Annotated

import duckdb
import typer

from tradepartner.adapters.broker import Broker, DuplicateClientOrderIdError, UnknownOrderError
from tradepartner.calendar import next_session, session_close
from tradepartner.config import RiskConfig, Settings
from tradepartner.execution.lock import LockHeld, run_lock
from tradepartner.picks import record
from tradepartner.picks.rules import (
    Facts,
    PicksConfig,
    PlannedOrder,
    account_guard,
    benchmark_values,
    max_drawdown,
    parse_pick_file,
    plan_orders,
    validate,
)
from tradepartner.store.journal import open_window

BrokerFactory = Callable[[Settings, Callable[[], datetime], str], Broker]


def picks_dir(s: Settings, cfg: PicksConfig) -> Path:
    """The records directory: `data_dir` under the store's folder unless it is absolute."""
    return Path(s.store.path).parent / cfg.data_dir


def _fail(message: str) -> typer.Exit:
    typer.echo(message, err=True)
    return typer.Exit(1)


def _bars(
    conn: duckdb.DuckDBPyConnection, ticker: str, now: datetime, window: int
) -> list[tuple[date, float, float]]:
    """(session, close, volume) of the latest `window` bars of the listing with the newest
    bar, read as of `now` only (no look-ahead)."""
    best: list[tuple[date, float, float]] = []
    ids = conn.execute(
        "SELECT DISTINCT security_id FROM listings WHERE ticker = ? AND known_at <= ?",
        [ticker, now],
    ).fetchall()
    for (sid,) in ids:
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


def add_picks_commands(
    app: typer.Typer,
    *,
    settings: Callable[[], Settings],
    clock: Callable[[], datetime],
    broker: BrokerFactory,
) -> None:
    """Register the `picks` command group on `app`."""
    picks_app = typer.Typer(no_args_is_help=True, help="The weekly pick-list paper book.")
    app.add_typer(picks_app, name="picks")

    @picks_app.command("run")
    def run(
        file: Annotated[Path, typer.Option(help="the weekly pick file")],
        dry_run: Annotated[
            bool, typer.Option("--dry-run/--no-dry-run", help="print orders, send none")
        ] = True,
    ) -> None:
        """Validate the list, store it, and send (or with --dry-run only print) the orders.
        Holds the book's run lock, so `paper start` and a second run cannot race it."""
        try:
            with run_lock(settings(), PicksConfig().book_id):
                _run(file, dry_run)
        except LockHeld as err:
            raise _fail(f"refused: {err}") from None

    def _run(file: Path, dry_run: bool) -> None:
        s, cfg, risk, now = settings(), PicksConfig(), RiskConfig(), clock()
        directory = picks_dir(s, cfg)
        try:
            picks = parse_pick_file(file.read_text(encoding="utf-8"))
        except (OSError, ValueError) as err:
            raise _fail(f"bad pick file: {err}") from None
        try:
            session = next_session(picks.list_date)
            closed = session_close(picks.list_date)
            session_end = session_close(session)
        except ValueError as err:
            raise _fail(f"bad list date: {err}") from None
        if now < closed:
            raise _fail("the list is dated before its Friday close has passed")
        if now >= session_end:
            raise _fail(f"session {session} is over; this list is stale")
        if not Path(s.store.path).exists():
            raise _fail(f"no store at {s.store.path}")
        tickers = [p.ticker for p in picks.picks]
        with duckdb.connect(s.store.path, read_only=True) as conn:
            window_open = open_window(conn, cfg.book_id) is not None
            raw = store_facts(conn, tickers, now, cfg.liquidity_window)
        b = broker(s, clock, cfg.book_id)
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
            for line in problems:
                typer.echo(f"refused: {line}", err=True)
            raise typer.Exit(1)
        held = _held_prices(s, positions, now)
        stale = [
            f"{t}: held, last close {d} is older than the list"
            for t, (d, _) in sorted(held.items())
            if d is None or d < picks.list_date
        ]
        stale += [f"{t}: held, no price" for t in sorted(set(positions) - set(held))]
        if stale:
            for line in stale:
                typer.echo(f"refused: {line}", err=True)
            raise typer.Exit(1)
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
        typer.echo(
            f"{mode}: list {picks.list_date}, orders for session {session}, book {cfg.book_id}"
        )
        if not dry_run:
            try:
                record.store_list(directory, picks, now, cfg.weeks)
            except record.RecordError as err:
                raise _fail(f"refused: {err}") from None
        for line in send_orders(b, orders, directory, now, cfg.book_id, dry_run=dry_run):
            typer.echo(line)
        if not dry_run:
            record.note_equity(directory, now, account.equity)
        if not orders:
            typer.echo("  nothing to do")

    @picks_app.command("report")
    def report() -> None:
        """Book against the same cash in the benchmark, with each one's max drawdown."""
        s, cfg, now = settings(), PicksConfig(), clock()
        directory = picks_dir(s, cfg)
        b = broker(s, clock, cfg.book_id)
        record.note_equity(directory, now, b.account().equity)
        snaps = record.equity_snapshots(directory)
        start_at, start_cash = snaps[0]
        days = [at.astimezone(UTC).date() for at, _ in snaps]
        book = [v for _, v in snaps]
        typer.echo(f"since {start_at.date()} from ${start_cash:,.2f}, {len(snaps)} snapshots")
        typer.echo(_line("book", book, start_cash))
        for name in cfg.benchmarks:
            with duckdb.connect(s.store.path, read_only=True) as conn:
                closes, divs = _benchmark_rows(conn, name, now, days[0])
            if days[0] not in closes:
                typer.echo(f"{name}: no close on {days[0]}; ingest first")
                continue
            vals = benchmark_values(start_cash, days[0], closes, divs, days)
            typer.echo(_line(name, vals, start_cash))
        typer.echo(
            "book is the account's equity (fills at the paper price, no fee model); "
            "drawdown is over the snapshots taken, not every day"
        )


def _line(name: str, values: list[float], start_cash: float) -> str:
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
) -> list[str]:
    """Send each order once (a repeated client order id is never sent again); with
    `dry_run` only describe them. Returns the lines to print."""
    lines: list[str] = []
    for o in orders:
        r = o.request
        size = f"${r.notional:.2f}" if r.notional is not None else f"{r.quantity} sh"
        if dry_run:
            lines.append(f"  would {o.note} {r.symbol} {size} [{r.client_order_id}]")
        elif _exists(b, r.client_order_id):
            lines.append(f"  already sent {r.client_order_id}")
        else:
            record.note_opened(directory, book_id, r.symbol, now)
            try:
                b.submit(r)
            except DuplicateClientOrderIdError:
                lines.append(f"  already sent {r.client_order_id}")
                continue
            lines.append(f"  sent {o.note} {r.symbol} {size}")
    return lines


def _exists(b: Broker, client_order_id: str) -> bool:
    try:
        b.get_order(client_order_id)
    except UnknownOrderError:
        return False
    return True


def _held_prices(
    s: Settings, positions: dict[str, float], now: datetime
) -> dict[str, tuple[date | None, float]]:
    """(session, close) of each held name's last bar, to value sells."""
    if not positions:
        return {}
    with duckdb.connect(s.store.path, read_only=True) as conn:
        found = store_facts(conn, sorted(positions), now, 1)
    return {t: (v[0], v[1]) for t, v in found.items() if v[1] is not None}


def _benchmark_rows(
    conn: duckdb.DuckDBPyConnection, ticker: str, now: datetime, since: date
) -> tuple[dict[date, float], dict[date, float]]:
    ids = [
        r[0]
        for r in conn.execute(
            "SELECT DISTINCT security_id FROM listings WHERE ticker = ? AND known_at <= ?",
            [ticker, now],
        ).fetchall()
    ]
    closes: dict[date, float] = {}
    divs: dict[date, float] = {}
    for sid in ids:
        for d, c in conn.execute(
            "SELECT session, close FROM prices_daily WHERE security_id = ? AND known_at <= ? "
            "AND session >= ? QUALIFY row_number() OVER "
            "(PARTITION BY session ORDER BY known_at DESC) = 1",
            [sid, now, since],
        ).fetchall():
            closes[d] = c
        for d, a in conn.execute(
            "SELECT ex_date, ratio_or_amount FROM corporate_actions WHERE security_id = ? "
            "AND action_type = 'dividend' AND NOT cancelled AND known_at <= ? AND ex_date >= ? "
            "QUALIFY row_number() OVER (PARTITION BY source_action_id, ex_date "
            "ORDER BY known_at DESC) = 1",
            [sid, now, since],
        ).fetchall():
            divs[d] = a
    return closes, divs
